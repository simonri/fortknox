"""Port of src/lib/bank-feed/__tests__/cron.test.ts (15): the unattended side of Open Payments connections
(api.transactions.bank_feed_cron).

As in the TS the sync itself, the mail, the plan read and the connector are replaced; the rows, the sweep and the expiry
run against the database. Every session of a run is the test's one, which the fake sync never touches."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from api.companies import capabilities
from api.models.user import User
from api.settings import settings
from api.tests.banking.conftest import replica
from api.tests.banking.test_open_banking_sync import uid
from api.transactions import bank_consent_expiry_notification, bank_feed_connect, bank_feed_feed
from api.transactions.bank_feed_connect import AIS_CONNECT_TIMEOUT_MS, AIS_SYNC_TIMEOUT_MS
from api.transactions.bank_feed_cron import (
  ACCOUNT_STORE_MARGIN_MS,
  CATCHUP_PER_RUN,
  CRON_ROUTE_LIMIT_MS,
  CRON_TIME_BUDGET_MS,
  RENEWAL_NOTICE_DAYS,
  STUCK_AFTER_MS,
  SYNC_SLOTS,
  SYNC_WINDOW_MS,
  is_scheduled_now,
  next_scheduled_time,
  renewal_deep_link,
  run_open_payments_cron,
  sync_slot_of,
  sync_window_of,
)
from api.transactions.bank_feed_feed import CONSENT_EXPIRED_MESSAGE
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

HOUR = 60 * 60 * 1000
DAY = 24 * HOUR
CONN = uid("conn-1")


def ms(iso: str) -> float:
  return datetime.fromisoformat(iso).timestamp() * 1000


NOW = ms("2026-10-12T10:20:00Z")


def at(value: float) -> datetime:
  return datetime.fromtimestamp(value / 1000, UTC)


def wall() -> float:
  return datetime.now(UTC).timestamp() * 1000


def off_slot(prefix: str, moment: float, count: int = 1) -> list[str]:
  """Names whose window is not open at `moment`."""
  return [name for name in (f"{prefix}{i}" for i in range(50)) if not is_scheduled_now(uid(name), moment)][:count]


class Log:
  def __init__(self) -> None:
    self.errors: list[tuple[str, dict[str, Any]]] = []

  def error(self, message: str, /, **fields: Any) -> None:
    self.errors.append((message, fields))

  def info(self, *_: Any, **__: Any) -> None: ...

  warning = info


class World:
  def __init__(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.user, self.monkeypatch = session, str(user.id), monkeypatch
    self.log = Log()
    self.names: dict[str, str] = {}
    self.companies: set[str] = set()
    self.runs: list[dict[str, Any]] = []
    self.outcomes: list[dict[str, Any]] = []
    self.sync: Callable[[dict[str, Any]], Any] | None = None
    self.mails: list[tuple[str, Any, bool, str, str | None]] = []
    self.entitled = {"co-1"}

  async def run_sync(self, _session: AsyncSession, input_: dict[str, Any]) -> dict[str, Any]:
    self.runs.append(input_)
    if self.sync:
      await self.sync(input_)
    return self.outcomes.pop(0) if self.outcomes else {"ok": True}

  async def notify(self, _s: Any, connection: Any, days: Any, expired: bool, base_url: str, *, renewal_url: str | None = None) -> None:
    self.mails.append((self.names[connection["id"]], days, expired, base_url, renewal_url))

  async def entitled_ids(self, _s: Any, ids: list[str], key: str) -> set[str]:
    assert key == "bank_sync"
    return {uid(name) for name in self.entitled} & set(ids)

  async def add(self, name: str = "conn-1", moment: float = NOW, **overrides: Any) -> None:
    """A connection last synced 12 hours before `moment` (due by age), consent valid, lease free."""
    company = overrides.pop("company", "co-1")
    row: dict[str, Any] = {
      "id": uid(name),
      "company_id": uid(company),
      "user_id": self.user,
      "provider": "open_payments",
      "aggregator": "open_payments",
      "bank_name": "Swedbank",
      "bic": "SWEDSESS",
      "status": "active",
      "session_id": f"consent-{name}",
      "consent_expires": at(moment + 30 * DAY),
      "last_synced_at": at(moment - 12 * HOUR),
      "last_expiry_notification_at": None,
      "sync_lease_until": at(0),
      "created_at": at(ms("2026-10-01T00:00:00Z")),
      "accounts_data": '[{"uid": "A", "enabled": true}]',
      "consent_attempt": None,
      **overrides,
    }
    self.names[row["id"]] = name
    async with replica(self.session):
      if company not in self.companies:
        self.companies.add(company)
        await self.session.execute(
          text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'Bolag', 'aktiebolag', :u)"), {"id": uid(company), "u": self.user}
        )
      values = ", ".join(f"CAST(:{k} AS jsonb)" if k in ("accounts_data", "consent_attempt") else f":{k}" for k in row)
      await self.session.execute(text(f"INSERT INTO bank_connections ({', '.join(row)}) VALUES ({values})"), row)

  async def pending(self, name: str, created: float, state: str | None, started: float | None = None, **overrides: Any) -> None:
    attempt = None if state is None else f'{{"state": "{state}", "started_at": "{at(started if started is not None else created).isoformat()}"}}'
    await self.add(name, status="pending", created_at=at(created), consent_attempt=attempt, consent_expires=None, last_synced_at=None, **overrides)

  async def statuses(self) -> dict[str, tuple[str, str | None]]:
    rows = await self.session.execute(text("SELECT id::text, status, error_message FROM bank_connections"))
    return {self.names[r[0]]: (r[1], r[2]) for r in rows}

  async def run(self, **options: Any) -> dict[str, Any]:
    @asynccontextmanager
    async def opened() -> AsyncIterator[AsyncSession]:
      yield self.session

    return await run_open_payments_cron(opened, self.log, **{"now": NOW, **options})

  def synced(self) -> list[str]:
    return sorted(self.names[r["connectionId"]] for r in self.runs)


CONNECT = object()


@pytest.fixture
def world(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, user, monkeypatch)
  monkeypatch.setattr(settings, "OPENPAYMENTS_READING_COMPANY_IDS", "*")
  monkeypatch.setattr(bank_feed_feed, "run_open_payments_sync", world.run_sync)
  monkeypatch.setattr(bank_consent_expiry_notification, "send_consent_expiry_notification", world.notify)
  monkeypatch.setattr(capabilities, "get_company_ids_with_capability", world.entitled_ids)
  monkeypatch.setattr(bank_feed_connect, "get_bank_feed_connect", lambda: CONNECT)
  return world


class TestTheSyncSchedule:
  def test_gives_every_connection_a_fixed_slot_and_two_windows_a_day_twelve_hours_apart(self) -> None:
    # The TS hash's own answers, so a connection keeps its windows across the switch.
    assert [sync_slot_of(i) for i in ("a", "ab", "conn-1")] == [97 % 72, (97 * 31 + 98) % 72, sync_slot_of("conn-1")]
    assert 0 <= sync_slot_of("d3b07384-d9a0-4c2a-9f1e-000000000001") < SYNC_SLOTS
    first = next_scheduled_time("conn-1", NOW)
    assert 0 <= first - NOW < SYNC_SLOTS * SYNC_WINDOW_MS
    assert is_scheduled_now("conn-1", first)
    assert is_scheduled_now("conn-1", first + 12 * HOUR)
    assert not is_scheduled_now("conn-1", first + SYNC_WINDOW_MS)
    assert sync_window_of(ms("2026-10-12T00:05:00Z")) == 0
    assert sync_window_of(ms("2026-10-12T23:55:00Z")) == 143

  def test_spreads_real_ids_across_the_slots_instead_of_piling_them_up(self) -> None:
    assert len({sync_slot_of(f"00000000-0000-4000-8000-{i:012d}") for i in range(200)}) > SYNC_SLOTS / 2


@pytest.mark.asyncio
class TestRunOpenPaymentsCron:
  async def test_removes_attempts_abandoned_for_an_hour_keeping_one_a_second_signatory_still_has_to_sign(self, world: World) -> None:
    await world.pending("old", NOW - 2 * HOUR, "pending", NOW - 1.5 * HOUR)
    await world.pending("restarted", NOW - 3 * HOUR, "pending", NOW - HOUR / 6)
    await world.pending("joint", NOW - 20 * HOUR, "partially_authorised")
    await world.pending("legacy", NOW - 2 * HOUR, None)
    # Not Open Payments' to remove.
    await world.pending("other-provider", NOW - 20 * HOUR, None, aggregator="enable_banking", provider="enable_banking")
    assert (await world.run())["staleAttemptsRemoved"] == 2
    assert set(await world.statuses()) == {"restarted", "joint", "other-provider"}

  async def test_expires_consents_that_have_run_out_and_sends_the_mail_once_each(self, world: World) -> None:
    now = next_scheduled_time(CONN, NOW)
    await world.add("gone", now, consent_expires=at(now - HOUR))
    await world.add("picker", now, status="pending_selection", consent_expires=at(now - HOUR))
    await world.add("conn-1", now)
    result = await world.run(now=now, base_url="https://app.test")
    assert result["expired"] == 2
    assert await world.statuses() == {"gone": ("expired", CONSENT_EXPIRED_MESSAGE), "picker": ("expired", CONSENT_EXPIRED_MESSAGE), "conn-1": ("active", None)}
    assert sorted(world.mails) == [("gone", 0, True, "https://app.test", None), ("picker", 0, True, "https://app.test", None)]
    assert result["synced"] == 1

  async def test_a_synced_row_a_newer_result_superseded_is_neither_expired_nor_mailed(self, world: World) -> None:
    """persistBankSyncFailure answering false, its superseded guard."""
    await world.add("raced", consent_expires=at(NOW - HOUR), last_synced_at=at(NOW + HOUR))
    assert (await world.run())["expired"] == 0
    assert (await world.statuses())["raced"] == ("active", None)
    assert world.mails == []

  async def test_mails_the_renewal_notice_once_inside_the_last_14_days_with_the_renew_link_and_not_when_a_renewal_is_in_flight(self, world: World) -> None:
    async def soon(name: str, **overrides: Any) -> None:
      await world.add(
        name,
        **{"consent_expires": at(NOW + 10 * DAY), "last_synced_at": at(NOW - HOUR), "created_at": at(ms("2026-04-15T00:00:00Z")), **overrides},
      )

    await soon("due-notice")
    # Told already: last_expiry_notification_at is the once.
    await soon("told", last_expiry_notification_at=at(NOW - 5 * DAY))
    # A younger row of the same company at the same bank is its renewal: nothing to ask for.
    await soon("renewing", company="co-2")
    await soon("renewal", company="co-2", created_at=at(NOW - HOUR), consent_expires=at(NOW + 170 * DAY))
    # Same company, another bank: its own lineage.
    await soon("other-bank", company="co-2", bic="ESSESESS", bank_name="SEB")
    # Far from expiry, and a picker that never synced: no notice.
    await world.add("far", company="co-4", last_synced_at=at(NOW - HOUR))
    await soon("picker", status="pending_selection")
    # A pending renewal (signing right now) also counts as in flight.
    await world.pending("signing", NOW - HOUR / 6, "pending", company="co-3")
    await soon("renewing-pending", company="co-3")
    result = await world.run(base_url="https://app.test")
    assert (result["renewalNoticed"], result["expired"]) == (2, 0)

    def link(name: str) -> str:
      return f"https://app.test/settings/connections?bank_connect={uid(name)}&renew=1"

    assert sorted(world.mails) == [(name, 10, False, "https://app.test", link(name)) for name in ("due-notice", "other-bank")]
    assert renewal_deep_link("https://app.test", "a b") == "https://app.test/settings/connections?bank_connect=a%20b&renew=1"
    assert RENEWAL_NOTICE_DAYS == 14

  async def test_syncs_the_connections_whose_window_is_open_catches_up_the_ones_that_waited_too_long_and_skips_the_rest(self, world: World) -> None:
    now = next_scheduled_time(uid("due"), NOW)
    [listed], [never], [waiting] = (off_slot(prefix, now) for prefix in ("listed", "never", "off"))
    world.monkeypatch.setattr(settings, "OPENPAYMENTS_READING_COMPANY_IDS", f"{uid('co-1')}, {uid('co-listed')}")
    await world.add("due", now)
    await world.add(listed, now, company="co-listed", last_synced_at=at(now - 15 * HOUR))
    await world.add(waiting, now)
    await world.add("fresh", now, last_synced_at=at(now - 10 * HOUR))
    await world.add("leased", now, sync_lease_until=at(now + HOUR))
    await world.add("empty", now, accounts_data='[{"uid": "A", "enabled": false}]')
    await world.add("stranger", now, company="co-other")
    await world.add("picker", now, status="pending_selection")
    await world.add(never, now, last_synced_at=None, status="error")
    # The summary tallies what the re-reads updated and whether each window carried the bank's enrichment.
    world.outcomes = [{"ok": True, "enriched_updated": 2, "window_enriched": True}, {"ok": True, "enriched_updated": 1, "window_enriched": False}]
    result = await world.run(now=now)
    assert result == {
      "connector": True,
      "staleAttemptsRemoved": 0,
      "expired": 0,
      "renewalNoticed": 0,
      "due": 3,
      "synced": 3,
      "failed": 0,
      "skipped": {"notAdmitted": 1, "notEntitled": 0, "noAccounts": 1, "fresh": 1, "leased": 1, "notScheduled": 1, "budget": 0},
      "caughtUp": 2,
      "stuck": 0,
      "enrichedUpdated": 3,
      "windowEnriched": {"yes": 1, "no": 1, "unknown": 1},
    }
    assert world.synced() == sorted(["due", listed, never])
    assert all((r["trigger"], r["unattended"], r["userId"], r["connect"]) == ("cron", True, world.user, CONNECT) for r in world.runs)

  async def test_an_empty_switch_admits_nobody(self, world: World) -> None:
    now = next_scheduled_time(CONN, NOW)
    world.monkeypatch.setattr(settings, "OPENPAYMENTS_READING_COMPANY_IDS", " , ")
    await world.add("conn-1", now)
    assert (await world.run(now=now))["skipped"]["notAdmitted"] == 1
    assert world.runs == []

  async def test_caps_the_catch_ups_per_run_and_runs_one_connection_at_a_time_per_bank(self, world: World) -> None:
    # Sparbanker carry their own names but one BIC; SEB and Nordea are their own banks. The TS's row without a BIC cannot be
    # stored: the table requires one of an Open Payments connection.
    banks = [("Sparbanken Nord", "SWEDSESS"), ("Swedbank", "SWEDSESS"), ("Bjursås Sparbank", "SWEDSESS"), ("SEB", "ESSESESS"), ("Nordea", "NDEASESS")]
    bank_of: dict[str, str] = {}
    for i, name in enumerate(off_slot("late", NOW, CATCHUP_PER_RUN + 2)):
      bank_name, bic = banks[i % len(banks)]
      bank_of[uid(name)] = bic
      await world.add(name, bank_name=bank_name, bic=bic, last_synced_at=at(NOW - (20 - i / 100) * HOUR))
    in_flight: list[str] = []
    most: dict[str, int] = {"bank": 0, "all": 0}

    async def slow(input_: dict[str, Any]) -> None:
      bank = bank_of[input_["connectionId"]]
      in_flight.append(bank)
      most["bank"] = max(most["bank"], in_flight.count(bank))
      most["all"] = max(most["all"], len(in_flight))
      await asyncio.sleep(0.005)
      in_flight.remove(bank)

    world.sync = slow
    result = await world.run()
    assert (result["caughtUp"], result["synced"], result["skipped"]["notScheduled"]) == (CATCHUP_PER_RUN, CATCHUP_PER_RUN, 2)
    assert most == {"bank": 1, "all": 3}

  async def test_never_reads_two_sparbank_connections_at_swedbank_at_once_whatever_their_names(self, world: World) -> None:
    names = off_slot("sb", NOW, 4)
    for name, bank_name in zip(names, ("Sparbanken Nord", "Bjursås Sparbank", "Sparbanken Skåne", "Swedbank"), strict=True):
      await world.add(name, bank_name=bank_name, last_synced_at=at(NOW - 20 * HOUR))
    in_flight = most = 0

    async def slow(_: dict[str, Any]) -> None:
      nonlocal in_flight, most
      in_flight += 1
      most = max(most, in_flight)
      await asyncio.sleep(0.005)
      in_flight -= 1

    world.sync = slow
    await world.run()
    assert (len(world.runs), most) == (4, 1)

  async def test_with_a_star_asks_the_paid_plan_and_counts_a_sync_that_answered_a_failure(self, world: World) -> None:
    now = next_scheduled_time(CONN, NOW)
    world.outcomes = [{"ok": False, "code": "BANK_SYNC_FAILED"}]
    await world.add("conn-1", now)
    await world.add("unpaid", now, company="co-free")
    result = await world.run(now=now)
    assert (result["due"], result["synced"], result["failed"], result["skipped"]["notEntitled"]) == (1, 0, 1, 1)

  async def test_a_sync_that_throws_is_logged_and_the_banks_next_connection_still_runs(self, world: World) -> None:
    first, second = off_slot("throw", NOW, 2)
    await world.add(first, last_synced_at=at(NOW - 21 * HOUR))
    await world.add(second, last_synced_at=at(NOW - 20 * HOUR))

    async def throws(input_: dict[str, Any]) -> None:
      if input_["connectionId"] == uid(first):
        raise RuntimeError("boom")

    world.sync = throws
    result = await world.run()
    assert (result["synced"], result["failed"]) == (1, 1)
    assert world.log.errors == [("open payments cron sync threw", {"connectionId": uid(first), "message": "boom"})]

  async def test_counts_the_budget_from_the_start_of_the_route_and_hands_every_sync_the_same_deadline(self, world: World) -> None:
    now = next_scheduled_time(CONN, NOW)
    started_at = wall() - 10_000
    await world.add("conn-1", now)
    await world.run(now=now, started_at=started_at)
    assert [r["deadlineMs"] for r in world.runs] == [started_at + CRON_TIME_BUDGET_MS]

  async def test_leaves_room_inside_the_300_s_for_the_slowest_account_started_last_its_balance_read_included(self) -> None:
    assert (AIS_SYNC_TIMEOUT_MS, AIS_CONNECT_TIMEOUT_MS) == (120_000, 30_000)
    assert CRON_TIME_BUDGET_MS + AIS_SYNC_TIMEOUT_MS + AIS_CONNECT_TIMEOUT_MS + ACCOUNT_STORE_MARGIN_MS <= CRON_ROUTE_LIMIT_MS
    assert (CRON_ROUTE_LIMIT_MS, CRON_TIME_BUDGET_MS) == (300_000, 130_000)

  async def test_starts_no_sync_once_the_budget_from_the_start_of_the_route_is_spent_and_counts_what_is_left(self, world: World) -> None:
    now = next_scheduled_time(CONN, NOW)
    await world.add("conn-1", now)
    result = await world.run(now=now, started_at=wall() - CRON_TIME_BUDGET_MS - 1)
    assert world.runs == []
    assert (result["due"], result["synced"], result["failed"], result["skipped"]["budget"]) == (1, 0, 0, 1)

  async def test_counts_a_sync_the_deadline_stopped_between_accounts_as_left_for_later_not_as_failed(self, world: World) -> None:
    now = next_scheduled_time(CONN, NOW)
    world.outcomes = [{"ok": False, "code": "BANK_SYNC_COOLDOWN", "deadline_reached": True}]
    await world.add("conn-1", now)
    result = await world.run(now=now)
    assert (result["synced"], result["failed"], result["skipped"]["budget"]) == (0, 0, 1)

  async def test_reports_an_active_connection_in_the_window_its_age_passes_48_hours_without_a_sync_and_in_that_window_every_day_after(
    self, world: World
  ) -> None:
    since, leased = at(NOW - STUCK_AFTER_MS), at(NOW + 30 * DAY)
    far = at(NOW + 90 * DAY)
    await world.add("stuck", last_synced_at=since, sync_lease_until=leased, consent_expires=far)
    # Already visible to the user as a failed connection, and reported when it failed.
    await world.add("errored", status="error", last_synced_at=since, sync_lease_until=leased, consent_expires=far)
    # Not ours to read: no plan.
    await world.add("unpaid", company="co-free", last_synced_at=since, consent_expires=far)
    # The window of the mark, and the same window on later days: a run that is skipped, or fails before this step, costs a
    # day, never the report.
    for moment, days in ((NOW, 0), (NOW + DAY, 1), (NOW + 3 * DAY + 5 * 60_000, 3)):
      world.log.errors.clear()
      assert (await world.run(now=moment))["stuck"] == 1
      [(message, fields)] = world.log.errors
      assert message == "open payments connection has not synced for 48 hours or more"
      assert (fields["connectionId"], fields["companyId"], fields["daysPastMark"]) == (uid("stuck"), uid("co-1"), days)
    # Every other run says nothing: once a day, not once a run.
    world.log.errors.clear()
    for moment in (NOW - SYNC_WINDOW_MS, NOW + SYNC_WINDOW_MS, NOW + DAY - SYNC_WINDOW_MS, NOW + DAY + SYNC_WINDOW_MS, NOW + 12 * HOUR):
      assert (await world.run(now=moment))["stuck"] == 0
    assert world.log.errors == []

  async def test_is_a_truthful_no_op_on_syncs_without_a_connector_key_after_the_sweep_and_the_expiry_pass(self, world: World) -> None:
    world.monkeypatch.setattr(bank_feed_connect, "get_bank_feed_connect", lambda: None)
    now = next_scheduled_time(CONN, NOW)
    await world.add("conn-1", now)
    await world.add("gone", now, consent_expires=at(now - HOUR))
    result = await world.run(now=now)
    assert (result["connector"], result["due"], result["synced"], result["expired"]) == (False, 0, 0, 1)
    assert world.runs == []
