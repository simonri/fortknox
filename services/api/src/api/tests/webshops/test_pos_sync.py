"""Port of src/lib/pos-sales/__tests__/sync.test.ts: the days a run fetches, what it stores and what the connection learns.

The TS faked the tables; here the rows are real and Connect is the double. A day's evaluation is test_pos_rules.py's."""

import json
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.money import round_ore, to_double
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.webshops.conftest import row
from api.tests.webshops.pos_day_model import pos_day, tender
from api.tests.webshops.pos_rows import insert_pos_connection, insert_pos_day
from api.webshop_orders import pos_sync
from api.webshop_orders.pos_connect_client import PosConnectDeps
from api.webshop_orders.pos_settings import DEFAULT_POS_SALES_SETTINGS, apply_pos_sales_settings_patch, resolve_pos_sales_settings
from api.webshop_orders.pos_sync import PosSyncResult, reevaluate_pos_days, store_pos_day, sync_pos_connection
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

CONFIG = {"baseUrl": "https://connect.example.se", "key": "gnubok_ck_test_key_value_123456"}
# 2026-10-03 08:00 Swedish time (CEST): 2026-10-02 is the latest closed day.
NOW = datetime(2026, 10, 3, 6, tzinfo=UTC)
RELEASED = datetime.fromtimestamp(0, UTC)
CATCH_UP = NOW + timedelta(minutes=50)

type Answer = Callable[[], httpx.Response]


def day(business_date: str, gross: float = 112) -> dict[str, Any]:
  vat = to_double(round_ore(gross - gross / 1.12))
  sales = {"net": to_double(round_ore(gross - vat)), "vat": vat, "gross": gross}
  return pos_day(businessDate=business_date, sales=sales, vatGroups=[{"ratePercent": 12, **sales}], tenders=[tender("card", gross)])


def response(business_date: str, gross: float = 112, sha: str = "a") -> dict[str, Any]:
  return {
    "provider": "heynow",
    "venueRef": "5550000000000001",
    "day": day(business_date, gross),
    "raw": {"contentType": "application/json", "body": f'{{"d":"{business_date}","g":{gross}}}', "sha256": sha * 64},
    "fetchedAt": "2026-10-03T06:00:00.000Z",
  }


def ok(business_date: str, gross: float = 112, sha: str = "a") -> Answer:
  return lambda: httpx.Response(200, json=response(business_date, gross, sha))


def fail(status: int, code: str, *, retryable: bool, retry_after: str | None = None) -> Answer:
  headers = {"retry-after": retry_after} if retry_after else {}
  return lambda: httpx.Response(status, json={"error": "x", "code": code, "retryable": retryable}, headers=headers)


TRANSIENT = fail(502, "CONNECTOR_POS_PROVIDER_ERROR", retryable=True)


class Venue:
  """One connection of the test user's company, and Connect answering per business date."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.id = UUID(int=0)
    self.answers: dict[str, Answer] = {}
    self.asked: list[str] = []

  async def connect(self, **columns: Any) -> None:
    self.id = await insert_pos_connection(self.session, self.company, **{"sync_from": date(2026, 9, 30), "next_run_at": NOW, **columns})

  async def _fetch(self, _url: str, init: Any) -> httpx.Response:
    asked = json.loads(init["body"])["businessDate"]
    self.asked.append(asked)
    return self.answers[asked]()

  async def sync(self, **options: Any) -> PosSyncResult:
    deps = PosConnectDeps(fetch=self._fetch, config=CONFIG, configured=True)
    return await sync_pos_connection(self.session, self.id, now=NOW, log=get_logger("test"), connect=deps, **options)

  async def connection(self) -> dict[str, Any]:
    return await row(self.session, "pos_connections", self.id)

  async def days(self) -> list[dict[str, Any]]:
    statement = text("SELECT * FROM pos_sales_days WHERE connection_id = :c ORDER BY business_date")
    return [dict(stored) for stored in (await self.session.execute(statement, {"c": self.id})).mappings()]

  async def booked_day(self, business_date: str, **columns: Any) -> UUID:
    period = await insert_period(self.session, self.company, self.user.id)
    entry, _ = await insert_entry(self.session, self.company, self.user.id, period, [("1686", 112, 0), ("3002", 0, 112)])
    booked = {"status": "booked", "journal_entry_id": entry, "booked_at": NOW, **columns}
    return await insert_pos_day(self.session, self.company, self.id, day(business_date), **booked)


@pytest_asyncio.fixture
async def venue(session: AsyncSession, company: UUID, user: User) -> Venue:
  return Venue(session, company, user)


def state(connection: dict[str, Any], *columns: str) -> tuple[Any, ...]:
  return tuple(connection[column] for column in columns)


class TestSyncPosConnection:
  async def test_fetches_every_closed_day_and_moves_the_cursor_over_the_gapless_run(self, venue: Venue) -> None:
    await venue.connect()
    venue.answers = {d: ok(d, gross) for d, gross in (("2026-09-30", 1120), ("2026-10-01", 2240), ("2026-10-02", 3360))}
    result = await venue.sync()
    fetched = ["2026-09-30", "2026-10-01", "2026-10-02"]
    assert result == PosSyncResult(str(venue.id), "synced", fetched=fetched, changed=fetched)
    assert venue.asked == fetched
    days = await venue.days()
    assert [state(d, "business_date", "status", "gross", "fetch_count") for d in days] == [
      (date(2026, 9, 30), "ready", 1120, 1),
      (date(2026, 10, 1), "ready", 2240, 1),
      (date(2026, 10, 2), "ready", 3360, 1),
    ]
    first = days[0]
    assert state(first, "raw_body", "raw_content_type", "raw_sha256") == ('{"d":"2026-09-30","g":1120}', "application/json", "a" * 64)
    assert state(first, "company_id", "currency", "net", "vat", "tips", "receipt_count") == (venue.company, "SEK", 1000, 120, 0, 1)
    assert state(first, "review_reasons", "fetched_at") == ([], NOW)
    assert (first["day"], first["tenders"], first["vat_groups"]) == ((model := day("2026-09-30", 1120)), model["tenders"], model["vatGroups"])
    connection = await venue.connection()
    assert state(connection, "synced_through", "health", "failures_in_row", "last_success_at") == (date(2026, 10, 2), "ok", 0, NOW)
    # Released, and the next run is the next morning (06:15 Swedish time).
    assert state(connection, "lease_until", "next_run_at") == (RELEASED, datetime(2026, 10, 4, 4, 15, tzinfo=UTC))

  async def test_spends_at_most_max_calls_and_comes_back_for_the_rest(self, venue: Venue) -> None:
    await venue.connect(sync_from=date(2026, 9, 25))
    venue.answers = {d: ok(d) for d in ("2026-09-25", "2026-09-26", "2026-09-27")}
    await venue.sync(max_calls=3)
    assert len(venue.asked) == 3
    # Days are still missing: due for the next hourly run, under the provider's hourly limit.
    assert state(await venue.connection(), "synced_through", "next_run_at") == (date(2026, 9, 27), CATCH_UP)

  async def test_reads_the_latest_unbooked_days_once_more_after_18_hours(self, venue: Venue) -> None:
    await venue.connect(synced_through=date(2026, 10, 2))
    for business_date in ("2026-10-01", "2026-10-02"):
      await insert_pos_day(venue.session, venue.company, venue.id, day(business_date), fetched_at=NOW - timedelta(hours=20))
    venue.answers = {"2026-10-01": ok("2026-10-01"), "2026-10-02": ok("2026-10-02", 224, "b")}
    result = await venue.sync()
    assert venue.asked == ["2026-10-01", "2026-10-02"]
    assert result.changed == ["2026-10-02"]
    first, second = await venue.days()
    assert state(first, "gross", "fetch_count", "raw_sha256") == (112, 2, "a" * 64)
    assert state(second, "gross", "fetch_count", "raw_sha256") == (224, 2, "b" * 64)
    assert second["day"] == day("2026-10-02", 224)

  @pytest.mark.parametrize("columns", [{"fetched_at": NOW - timedelta(hours=17)}, {"fetched_at": NOW - timedelta(hours=20), "fetch_count": 3}])
  async def test_does_not_read_a_fresh_or_often_read_day_again(self, venue: Venue, columns: dict[str, Any]) -> None:
    await venue.connect(synced_through=date(2026, 10, 2))
    await insert_pos_day(venue.session, venue.company, venue.id, day("2026-10-02"), **columns)
    assert (await venue.sync()).fetched == []

  async def test_never_rewrites_a_booked_day_a_different_answer_only_flags_it(self, venue: Venue) -> None:
    await venue.connect(synced_through=date(2026, 10, 1))
    await venue.booked_day("2026-10-02", raw_body="original")
    venue.answers = {"2026-10-02": ok("2026-10-02", 999, "c")}
    result = await venue.sync()
    assert (result.changed, result.changed_after_booking) == ([], ["2026-10-02"])
    (stored,) = await venue.days()
    assert state(stored, "raw_body", "gross", "status", "fetch_count") == ("original", 112, "booked", 1)
    assert state(stored, "changed_after_booking", "latest_raw_sha256", "latest_fetched_at") == (True, "c" * 64, NOW)

    # The first answer again: the day stays flagged until a person looks at it.
    venue.answers = {"2026-10-02": ok("2026-10-02")}
    result = await venue.sync(dates=["2026-10-02"])
    assert (result.fetched, result.changed_after_booking) == (["2026-10-02"], [])
    (stored,) = await venue.days()
    assert state(stored, "changed_after_booking", "latest_raw_sha256") == (True, "c" * 64)

  async def test_marks_action_required_when_the_provider_has_not_opened_the_venue(self, venue: Venue) -> None:
    await venue.connect()
    code = "CONNECTOR_POS_PROVIDER_ACCESS_DENIED"
    venue.answers = {"2026-09-30": fail(422, code, retryable=False)}
    result = await venue.sync()
    assert (result.status, result.error_code, result.retryable) == ("failed", code, False)
    connection = await venue.connection()
    assert state(connection, "health", "health_code", "failures_in_row", "synced_through") == ("action_required", code, 1, None)
    assert state(connection, "last_error_code", "last_error_at", "last_success_at") == (code, NOW, None)
    assert state(connection, "lease_until", "next_run_at") == (RELEASED, NOW + timedelta(hours=6))

  async def test_waits_out_the_provider_limit_keeping_what_it_fetched_before(self, venue: Venue) -> None:
    await venue.connect()
    limited = fail(429, "CONNECTOR_POS_PROVIDER_RATE_LIMITED", retryable=True, retry_after="1800")
    venue.answers = {"2026-09-30": ok("2026-09-30"), "2026-10-01": limited}
    assert (await venue.sync()).fetched == ["2026-09-30"]
    assert state(await venue.connection(), "health", "synced_through", "next_run_at") == ("degraded", date(2026, 9, 30), NOW + timedelta(seconds=1800))

  @pytest.mark.parametrize(("failures", "minutes"), [(0, 15), (2, 60), (5, 360), (40, 360)])
  async def test_backs_off_after_transient_failures(self, venue: Venue, failures: int, minutes: int) -> None:
    await venue.connect(failures_in_row=failures)
    venue.answers = {"2026-09-30": TRANSIENT}
    await venue.sync()
    assert (await venue.connection())["next_run_at"] == NOW + timedelta(minutes=minutes)

  async def test_reports_the_turn_to_action_required_once_after_six_transient_failures(self, venue: Venue) -> None:
    await venue.connect(failures_in_row=5, health="degraded")
    venue.answers = {"2026-09-30": TRANSIENT}
    with capture_logs() as logs:
      await venue.sync()
    assert state(await venue.connection(), "health", "failures_in_row") == ("action_required", 6)
    assert [entry for entry in logs if entry["log_level"] == "error"] == [
      {
        "event": "pos connection needs action; days are no longer fetched",
        "log_level": "error",
        "connectionId": str(venue.id),
        "companyId": str(venue.company),
        "code": "CONNECTOR_POS_PROVIDER_ERROR",
        "failuresInRow": 6,
      }
    ]
    # The six-hourly retry of a connection that already waits for a person.
    with capture_logs() as logs:
      await venue.sync()
    assert state(await venue.connection(), "health", "failures_in_row") == ("action_required", 7)
    assert [entry for entry in logs if entry["log_level"] == "error"] == []

  async def test_a_transient_failure_below_the_limit_stays_a_warning(self, venue: Venue) -> None:
    await venue.connect()
    venue.answers = {"2026-09-30": TRANSIENT}
    with capture_logs() as logs:
      await venue.sync()
    assert (await venue.connection())["health"] == "degraded"
    assert [entry["log_level"] for entry in logs if entry["event"].startswith("pos ")] == ["warning"]

  async def test_checks_the_deadline_before_each_day_and_releases_the_lease(self, venue: Venue, monkeypatch: pytest.MonkeyPatch) -> None:
    await venue.connect()
    clock = {"ms": time.time() * 1000}
    deadline_ms = int(clock["ms"]) + 60_000
    monkeypatch.setattr(pos_sync, "time", type("Clock", (), {"time": staticmethod(lambda: clock["ms"] / 1000)}))

    def used_up() -> httpx.Response:
      clock["ms"] = deadline_ms + 1
      return ok("2026-09-30")()

    venue.answers = {"2026-09-30": used_up}
    result = await venue.sync(deadline_ms=deadline_ms)
    assert (result.status, result.fetched, result.stopped_early) == ("synced", ["2026-09-30"], True)
    connection = await venue.connection()
    assert state(connection, "synced_through", "health", "failures_in_row", "lease_until") == (date(2026, 9, 30), "ok", 0, RELEASED)
    # The rest with the next hourly run, not tomorrow morning: due before the tick an hour after the one that began this run.
    assert connection["next_run_at"] == CATCH_UP
    assert connection["next_run_at"] < NOW - timedelta(minutes=4) + timedelta(hours=1)

  async def test_a_run_stopped_before_its_first_day_only_releases_the_lease(self, venue: Venue) -> None:
    code = "CONNECTOR_POS_PROVIDER_ERROR"
    await venue.connect(health="action_required", health_code=code, failures_in_row=6, last_error_code=code)
    result = await venue.sync(deadline_ms=int(time.time() * 1000) - 1)
    assert (result.status, result.fetched, result.stopped_early, venue.asked) == ("synced", [], True, [])
    connection = await venue.connection()
    # Still waiting for a person, and no success was stamped.
    assert state(connection, "health", "health_code", "failures_in_row", "last_success_at") == ("action_required", code, 6, None)
    assert state(connection, "lease_until", "next_run_at") == (RELEASED, CATCH_UP)

  async def test_leaves_a_leased_connection_alone_and_reports_an_ended_one(self, venue: Venue) -> None:
    await venue.connect(lease_until=NOW + timedelta(minutes=1))
    assert (await venue.sync()).status == "locked"
    await venue.connect(status="disconnected")
    assert (await venue.sync()).status == "inactive"
    assert venue.asked == []

  @pytest.mark.parametrize("synced_through", [date(2026, 10, 2), date(2026, 9, 30)])
  async def test_fetches_the_days_a_person_asks_for_never_today_and_leaves_the_cursor_alone(self, venue: Venue, synced_through: date) -> None:
    await venue.connect(synced_through=synced_through)
    venue.answers = {"2026-10-01": ok("2026-10-01")}
    result = await venue.sync(dates=["2026-10-01", "2026-10-03", "2026-09-01"])
    assert (result.fetched, venue.asked) == (["2026-10-01"], ["2026-10-01"])
    assert (await venue.connection())["synced_through"] == synced_through


class TestStorePosDay:
  async def test_a_booking_that_claims_the_day_during_the_fetch_wins(self, venue: Venue, monkeypatch: pytest.MonkeyPatch) -> None:
    await venue.connect()
    await venue.booked_day("2026-10-02")
    unbooked = {**(await venue.days())[0], "journal_entry_id": None}
    read = pos_sync.attempt

    async def stale(session: AsyncSession, statement: Any, params: Any = None) -> Any:
      result = await read(session, statement, params)
      return pos_sync.DbResult([unbooked]) if "SELECT id, journal_entry_id" in str(statement) else result

    monkeypatch.setattr(pos_sync, "attempt", stale)
    settings = resolve_pos_sales_settings({})
    outcome = await store_pos_day(venue.session, await venue.connection(), response("2026-10-02", 999, "c"), settings, NOW)
    assert outcome == "changed_after_booking"
    assert state((await venue.days())[0], "gross", "changed_after_booking") == (112, True)

  async def test_a_day_another_run_stored_first_is_stored_over(self, venue: Venue, monkeypatch: pytest.MonkeyPatch) -> None:
    await venue.connect()
    await insert_pos_day(venue.session, venue.company, venue.id, day("2026-10-02"))
    read, unseen = pos_sync.attempt, [True]

    async def late(session: AsyncSession, statement: Any, params: Any = None) -> Any:
      if "SELECT id, journal_entry_id" in str(statement) and unseen:
        unseen.pop()
        return pos_sync.DbResult([])
      return await read(session, statement, params)

    monkeypatch.setattr(pos_sync, "attempt", late)
    settings = resolve_pos_sales_settings({})
    assert await store_pos_day(venue.session, await venue.connection(), response("2026-10-02", 224, "b"), settings, NOW) == "updated"
    (stored,) = await venue.days()
    assert state(stored, "gross", "fetch_count") == (224, 2)


class TestReevaluatePosDays:
  async def test_judges_unbooked_days_against_new_settings(self, venue: Venue) -> None:
    await venue.connect()
    await insert_pos_day(venue.session, venue.company, venue.id, day("2026-10-01"))
    await venue.booked_day("2026-10-02")
    settings = apply_pos_sales_settings_patch(DEFAULT_POS_SALES_SETTINGS, {"tender_accounts": {"card": None}})
    assert await reevaluate_pos_days(venue.session, venue.id, settings) == 1
    assert [d["status"] for d in await venue.days()] == ["needs_review", "booked"]
