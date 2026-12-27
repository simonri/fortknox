"""Ports of src/extensions/general/skatteverket/__tests__/skattekonto-sync-takeover.test.ts (the fetch's lower bound),
skattekonto-sync-expired-owner.test.ts, skattekonto-sync-unavailable.test.ts and skattekonto-sync-withdrawn-upcoming.test.ts: what the sync
asks for and what it does with an answer that carries no rows. The rows it stores: test_skattekonto_sync_rows.py."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.dates import today_iso_stockholm
from api.skatteverket import skattekonto_sync
from api.skatteverket.api_client import SYSTEM_AUTH, SkvAuth
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.skattekonto_client import SkatteverketSkattekontoError
from api.skatteverket.skattekonto_dedup import compute_dedup_key
from api.skatteverket.skattekonto_sync import SKATTEKONTO_UNAVAILABLE_KEY, skattekonto_unavailable_reason
from api.tests.banking.ingest_world import failing_statement
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks
from api.tests.skatteverket.syncing import SALDO, TRANSAKTIONER, Syncing, upcoming, without
from api.tests.skatteverket.world import answer

pytestmark = pytest.mark.asyncio


def day_ago(days: int) -> date:
  return date.fromisoformat(today_iso_stockholm()) - timedelta(days=days)


async def asked_from(syncing: Syncing, start: date) -> str | None:
  """The datumFrom the sync sends for a company whose bookkeeping started on the day."""
  await syncing.period(start, date(start.year + 1, 6, 30))
  await syncing.sync()
  [call] = syncing.world.skv.to(TRANSAKTIONER)
  return call.query.get("datumFrom")


class TestLowerBound:
  async def test_a_system_sync_nobody_asked_for_is_audited_with_no_user(self, syncing: Syncing) -> None:
    syncing.world.system_auth("on")
    await syncing.sync(SYSTEM_AUTH)
    audited = await syncing.world.audit(syncing.company_id)
    assert {(row["endpoint"], row["user_id"], row["auth_mode"]) for row in audited} == {
      ("skattekonto/saldo", None, "system"),
      ("skattekonto/transaktioner", None, "system"),
    }

  async def test_sends_the_earliest_period_start_inside_skatteverkets_window(self, syncing: Syncing) -> None:
    """Without it an enskild firma's owner gets their private rows from before the firma."""
    start = day_ago(100)
    await syncing.period(date(start.year + 2, 1, 1), date(start.year + 2, 12, 31))
    assert await asked_from(syncing, start) == start.isoformat()
    # A sync on a personal token is audited against its user.
    assert {str(row["user_id"]) for row in await syncing.world.audit(syncing.company_id)} == {syncing.doors.user_id}

  # 800 days: Skatteverket would answer, with a wider window than its default. 1690: past its limit, refused with felkod 2.
  @pytest.mark.parametrize("days", [800, 1690])
  async def test_sends_none_when_the_bookkeeping_started_before_the_default_window(self, syncing: Syncing, days: int) -> None:
    assert await asked_from(syncing, day_ago(days)) is None

  @pytest.mark.parametrize(
    ("instant", "first_day"),
    [pytest.param("2026-07-01T23:30:00+00:00", date(2024, 12, 24), id="summer"), pytest.param("2026-01-15T23:30:00+00:00", date(2024, 7, 10), id="winter")],
  )
  @pytest.mark.parametrize("later", [0, 1])
  async def test_the_default_window_is_counted_from_the_swedish_day(
    self, syncing: Syncing, monkeypatch: pytest.MonkeyPatch, instant: str, first_day: date, later: int
  ) -> None:
    """23:30 UTC is already the next day in Stockholm: a bound on the first day of Skatteverket's own window adds nothing."""
    monkeypatch.setattr(skattekonto_sync, "today_iso_stockholm", lambda: today_iso_stockholm(datetime.fromisoformat(instant)))
    start = first_day + timedelta(days=later)
    assert await asked_from(syncing, start) == (start.isoformat() if later else None)

  async def test_sends_none_when_the_company_has_no_fiscal_period_yet(self, syncing: Syncing) -> None:
    await syncing.sync()
    [call] = syncing.world.skv.to(TRANSAKTIONER)
    assert call.query == {}


class TestEvents:
  """Untested in the TS: the saldo's sign flip."""

  @pytest.mark.parametrize(("before", "after", "changes"), [(500, -10.5, [(500, Decimal("-10.5"))]), (-1, 0, [(-1, 0)]), (500, 20, [])])
  async def test_announces_a_saldo_that_changed_sign(self, syncing: Syncing, before: float, after: float, changes: list[tuple[Any, Any]]) -> None:
    for saldo in (before, after):
      syncing.answers(saldo=saldo)
      await syncing.sync()
    events = syncing.doors.emit.events
    assert [event.payload.balance_skv for event in events if event.type == "skattekonto.synced"] == [before, Decimal(str(after))]
    changed = [event.payload for event in events if event.type == "skattekonto.balance.changed"]
    assert [(payload.previous_balance, payload.current_balance) for payload in changed] == changes


class TestExpiredConnection:
  """Only the token's owner can redo the BankID consent."""

  @pytest.fixture(autouse=True)
  def _dead(self, syncing: Syncing) -> None:
    syncing.world.skv.on(SALDO, answer({"message": "expired"}, 401))

  async def test_the_event_names_the_owner_not_the_member_who_synced(self, syncing: Syncing) -> None:
    member = await insert_user(syncing.session)
    await insert_company_member(syncing.session, UUID(syncing.company_id), member, "member")
    owner = syncing.doors.user_id
    with pytest.raises(SkatteverketAuthError):
      await syncing.sync(SkvAuth("user", owner, syncing.company_id), user_id=member)
    [event] = syncing.bus
    assert event.type == "skattekonto.connection.expired"
    assert (event.payload.reason, event.payload.user_id, event.payload.company_id) == ("SESSION_EXPIRED", owner, syncing.company_id)

  async def test_a_sync_on_ones_own_token_names_oneself(self, syncing: Syncing) -> None:
    with pytest.raises(SkatteverketAuthError):
      await syncing.sync()
    [event] = syncing.bus
    assert event.payload.user_id == syncing.doors.user_id


class TestUnavailable:
  """Skatteverket answers with a state of the account, not data."""

  async def test_a_404_records_no_account_and_raises_without_an_expired_event(self, syncing: Syncing) -> None:
    syncing.world.skv.on(SALDO, answer("", 404))
    with pytest.raises(SkatteverketSkattekontoError, match="Inget skattekonto är registrerat hos Skatteverket."):
      await syncing.sync()
    state = await syncing.value(SKATTEKONTO_UNAVAILABLE_KEY)
    assert set(state) == {"reason", "since", "checkedAt"}
    assert (state["reason"], state["since"]) == ("no_account", state["checkedAt"])
    assert syncing.bus == []

  async def test_a_repeat_of_the_same_answer_keeps_when_it_started(self, syncing: Syncing) -> None:
    since = "2026-10-20T10:00:00.000Z"
    await syncing.settings.set(SKATTEKONTO_UNAVAILABLE_KEY, {"reason": "no_account", "since": since, "checkedAt": since})
    syncing.world.skv.on(SALDO, answer("", 404))
    with pytest.raises(SkatteverketSkattekontoError):
      await syncing.sync()
    state = await syncing.value(SKATTEKONTO_UNAVAILABLE_KEY)
    assert state["since"] == since
    assert state["checkedAt"] > since

  async def test_felkod_6_records_not_authorized(self, syncing: Syncing) -> None:
    since = "2026-10-20T10:00:00.000Z"
    await syncing.settings.set(SKATTEKONTO_UNAVAILABLE_KEY, {"reason": "no_account", "since": since, "checkedAt": since})
    syncing.world.skv.on(SALDO, answer({"felkod": 6, "felmeddelande": "Behörighet saknas"}, 403))
    with pytest.raises(SkatteverketAuthError) as denied:
      await syncing.sync()
    assert denied.value.code == "BEHORIGHET_SAKNAS"
    state = await syncing.value(SKATTEKONTO_UNAVAILABLE_KEY)
    # Another state than the one stored starts now.
    assert (state["reason"], state["since"]) == ("not_authorized", state["checkedAt"])

  async def test_a_real_failure_records_nothing(self, syncing: Syncing) -> None:
    syncing.world.skv.on(SALDO, answer({"felkod": 4}, 500))
    with pytest.raises(SkatteverketSkattekontoError, match="Internt fel hos Skatteverket"):
      await syncing.sync()
    assert await syncing.value(SKATTEKONTO_UNAVAILABLE_KEY) is None

  async def test_a_failing_state_write_never_masks_skatteverkets_answer(self, syncing: Syncing) -> None:
    syncing.world.skv.on(SALDO, answer("", 404))
    async with failing_statement(syncing.session, "INSERT INTO extension_data", "db down"):
      with pytest.raises(SkatteverketSkattekontoError, match="Inget skattekonto är registrerat hos Skatteverket."):
        await syncing.sync()
    assert len(syncing.warnings("skattekonto unavailable state not recorded")) == 1

  async def test_a_sync_that_works_clears_the_state(self, syncing: Syncing) -> None:
    since = "2026-10-20T10:00:00.000Z"
    await syncing.settings.set(SKATTEKONTO_UNAVAILABLE_KEY, {"reason": "no_account", "since": since, "checkedAt": since})
    await syncing.sync()
    assert await syncing.value(SKATTEKONTO_UNAVAILABLE_KEY) is None

  @pytest.mark.parametrize(
    ("err", "reason"),
    [
      (SkatteverketSkattekontoError("x", None, 404), "no_account"),
      (SkatteverketSkattekontoError("x", 3, 400), "no_account"),
      (SkatteverketAuthError("x", "BEHORIGHET_SAKNAS"), "not_authorized"),
      (SkatteverketAuthError("x", "ACCESS_DENIED"), None),
      (SkatteverketAuthError("x", "SESSION_EXPIRED"), None),
      (SkatteverketSkattekontoError("x", None, 500), None),
      (Exception("x"), None),
    ],
  )
  async def test_names_the_two_states_and_nothing_else(self, err: Exception, reason: str | None) -> None:
    assert skattekonto_unavailable_reason(err) == reason


FORECAST = upcoming("2026-12-14", 10213, "Debiterad preliminärskatt")
FORECAST_KEY = compute_dedup_key(FORECAST)
REMOVAL = "DELETE FROM skattekonto_transactions"


class TestWithdrawnUpcoming:
  """The kommande list is Skatteverket's whole forecast: a row it no longer carries was withdrawn there."""

  async def forecast(self, syncing: Syncing, key: str = FORECAST_KEY, **columns: Any) -> str:
    return await syncing.stored(str(uuid4()), FORECAST, key, **({"status": "upcoming", "source": "api"} | columns))

  async def test_removes_a_stored_row_the_next_response_no_longer_carries(self, syncing: Syncing) -> None:
    await self.forecast(syncing)
    await syncing.sync()
    assert await syncing.rows() == []

  async def test_removes_nothing_when_the_body_carried_no_list_at_all(self, syncing: Syncing) -> None:
    row_id = await self.forecast(syncing)
    syncing.world.skv.on(TRANSAKTIONER, answer({"informationstext": []}))
    await syncing.sync()
    assert await syncing.ids() == {FORECAST_KEY: row_id}

  async def test_removes_only_unlinked_unignored_rows_the_api_wrote(self, syncing: Syncing, books: SkattekontoBooks) -> None:
    entry = UUID(await books.verifikat(("1630", 10213, 0), ("1930", 0, 10213), on="2026-12-14"))
    await self.forecast(syncing, "h:withdrawn")
    await self.forecast(syncing, "h:linked", journal_entry_id=entry)
    await self.forecast(syncing, "h:ignored", is_ignored=True)
    await self.forecast(syncing, "h:from a file", source="file_import")
    await self.forecast(syncing, "h:booked", status="booked")
    await syncing.sync()
    assert set(await syncing.ids()) == {"h:linked", "h:ignored", "h:from a file", "h:booked"}

  async def test_keeps_a_row_the_response_still_carries(self, syncing: Syncing) -> None:
    row_id = await self.forecast(syncing)
    syncing.answers(kommande=(FORECAST,))
    await syncing.sync()
    assert await syncing.ids() == {FORECAST_KEY: row_id}
    # Known already: it is not announced a second time.
    assert syncing.announced == []

  async def test_removes_nothing_when_a_kommande_row_came_back_unusable(self, syncing: Syncing) -> None:
    """The unusable row may be the stored one, so nothing is proven withdrawn."""
    row_id = await self.forecast(syncing)
    syncing.answers(kommande=(without(FORECAST, "beloppSkatteverket"),))
    await syncing.sync()
    assert await syncing.ids() == {FORECAST_KEY: row_id}

  async def test_a_failed_removal_does_not_fail_the_sync(self, syncing: Syncing) -> None:
    row_id = await self.forecast(syncing)
    async with failing_statement(syncing.session, REMOVAL):
      assert (await syncing.sync()).upcoming == 0
    assert await syncing.ids() == {FORECAST_KEY: row_id}
    assert len(syncing.warnings("withdrawn upcoming rows not removed")) == 1
