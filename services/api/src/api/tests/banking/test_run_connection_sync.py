"""Port of enable-banking/lib/__tests__/run-connection-sync.test.ts (22): what every door that starts a bank sync shares
(api.open_banking.run_connection_sync). As in the TS the bank reads, the persist, the sweep and the bus are replaced; the
SIE overlap, the stamp and the rows read back run against the database."""

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.events.bus import event_bus
from api.models.user import User
from api.open_banking import run_connection_sync
from api.open_banking.initial_sync_error import INITIAL_SYNC_TIMEOUT
from api.open_banking.run_connection_sync import ConnectionSyncOutcome
from api.reconciliation import service as reconciliation
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.conftest import insert_transaction, replica
from api.transactions import bank_sync, post_sync_sweep
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS: list[dict[str, Any]] = [{"uid": "acc-1", "ledger_account": "1930"}, {"uid": "acc-2", "ledger_account": "1931"}]


def result(**overrides: Any) -> dict[str, Any]:
  return {"imported": 2, "duplicates": 1, "errors": 0, "requestedFromDate": "2026-07-01", "historyNarrowed": False, **overrides}


class Log:
  def __init__(self) -> None:
    self.lines: list[tuple[str, str, Any]] = []

  def __getattr__(self, level: str) -> Any:
    return lambda message, *args: self.lines.append((level, message, args[0] if args else None))


class Sweep:
  applied, skipped_below_threshold, accounts = 3, 1, ()


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, str(company), str(user.id)
    self.connection = str(uuid4())
    self.log, self.error_log = Log(), Log()
    self.results: list[dict[str, Any]] = [result(), result()]
    self.fetch_error: Exception | None = None
    self.hang = False
    self.fetches: list[tuple[Any, ...]] = []
    self.persist, self.sweep = AsyncSpy(), AsyncSpy(Sweep())
    self.events: list[Any] = []

  async def sync_all(self, _session: Any, *args: Any) -> list[dict[str, Any]]:
    self.fetches.append(args)
    if self.hang:
      await asyncio.Event().wait()
    if self.fetch_error:
      raise self.fetch_error
    return self.results

  @property
  def options(self) -> dict[str, Any]:
    return self.fetches[-1][-1]

  @property
  def persisted(self) -> dict[str, Any]:
    return self.persist.last[1]

  async def emit(self, event: Any, **_: Any) -> None:
    # The rows are announced as the persisted sync left them.
    assert len(self.persist.calls) == 1
    self.events.append(event)

  async def import_sie(self) -> None:
    async with replica(self.session):
      await self.session.execute(
        text("""
          INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_year_start, fiscal_year_end)
          VALUES (:c, :u, 'a.se', 'hash', 4, 'completed', '2026-01-01', '2026-12-31')
        """),
        {"c": self.company, "u": self.user},
      )

  async def rows(self, count: int) -> list[str]:
    return [str(await insert_transaction(self.session, self.company, self.user)) for _ in range(count)]

  async def run(self, **overrides: Any) -> ConnectionSyncOutcome:
    kwargs: dict[str, Any] = {
      "company_id": self.company,
      "user_id": self.user,
      "connection": {"id": self.connection, "session_id": "session-1", "bank_name": None},
      "accounts": ACCOUNTS,
      "from_date": "2026-07-01",
      "to_date": "2026-10-01",
      "lookback_days": 92,
      "started_at": "2026-10-01T10:00:00.000Z",
      "log": self.log,
      **overrides,
    }
    return await run_connection_sync.run_connection_sync(self.session, **kwargs)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, company, user)
  async with replica(session):
    await session.execute(
      text("""
        INSERT INTO bank_connections (id, company_id, user_id, bank_name, status, session_id, provider)
        VALUES (:id, :c, :u, 'Banken', 'active', 'session-1', 'enable_banking')
      """),
      {"id": world.connection, "c": company, "u": user.id},
    )
  monkeypatch.setattr(run_connection_sync, "sync_all_accounts", world.sync_all)
  monkeypatch.setattr(run_connection_sync, "error_log", world.error_log)
  monkeypatch.setattr(post_sync_sweep, "error_log", world.error_log)
  monkeypatch.setattr(bank_sync, "persist_bank_sync_result", world.persist)
  monkeypatch.setattr(reconciliation, "run_unattended_reconciliation_sweep", world.sweep)
  monkeypatch.setattr(reconciliation, "to_sweep_summary", lambda *_, **__: {"summary": True})
  monkeypatch.setattr(event_bus, "emit", world.emit)
  return world


class TestRunConnectionSync:
  async def test_fetches_every_account_with_the_deepest_history_for_a_long_window_and_persists_the_result(self, world: World) -> None:
    world.results = [
      result(returnedMinBookingDate="2026-07-03", returnedMaxBookingDate="2026-09-30"),
      result(imported=5, returnedMinBookingDate="2026-07-02", returnedMaxBookingDate="2026-09-29"),
    ]
    outcome = await world.run()
    assert world.fetches == [(world.company, world.user, world.connection, ACCOUNTS, "2026-07-01", "2026-10-01", None, {"strategy": "longest"})]
    assert (outcome.imported, outcome.duplicates, outcome.returned_min, outcome.returned_max) == (7, 2, "2026-07-02", "2026-09-30")
    assert (outcome.history_from, outcome.sie_overlap, outcome.auto_matched) == (None, False, 0)
    assert world.sweep.calls == []
    assert world.persisted == {
      "companyId": world.company,
      "connectionId": world.connection,
      "sessionId": "session-1",
      "startedAt": "2026-10-01T10:00:00.000Z",
      "completedAt": outcome.completed_at,
      "accounts": ACCOUNTS,
    }

  async def test_treats_an_unanswered_sie_overlap_check_as_an_overlap(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_connection_sync, "SIE_IMPORT_IN_PLACE_SQL", "no_such_column")
    outcome = await world.run(lookback_days=7)
    assert outcome.sie_overlap is True
    assert world.options == {"skipAutoCategorization": True}
    assert len(world.sweep.calls) == 1
    [(level, message, fields)] = world.error_log.lines
    assert (level, message) == ("error", "SIE overlap check failed: treating the window as covered by an import")
    assert (fields["connectionId"], fields["companyId"], fields["code"]) == (world.connection, world.company, "42703")

  async def test_keeps_the_default_strategy_for_a_short_incremental_window(self, world: World) -> None:
    await world.run(lookback_days=7)
    assert world.options == {}

  async def test_hands_the_connections_bank_to_every_account_read_so_nordeas_card_holds_stay_out(self, world: World) -> None:
    await world.run(lookback_days=7, connection={"id": world.connection, "session_id": "session-1", "bank_name": "Nordea"})
    assert world.options == {"bankName": "Nordea"}

  async def test_hands_the_person_who_asked_to_every_account_read_and_nobody_when_none_did(self, world: World) -> None:
    signer = {"personalNumber": None, "ipAddress": "203.0.113.7", "userAgent": "Mozilla/5.0 test"}
    await world.run(lookback_days=7, signer=signer)
    assert world.options == {"signer": signer}
    await world.run(lookback_days=7)
    assert world.options == {}

  async def test_records_the_window_and_what_the_bank_returned_on_a_first_sync(self, world: World) -> None:
    world.results = [result(returnedMinBookingDate="2026-07-05", returnedMaxBookingDate="2026-09-30")] * 2
    await world.run(first_sync=True, lookback_days=7)
    assert world.options == {"strategy": "longest"}
    assert world.persisted["initialSync"] == {"requestedFrom": "2026-07-01", "returnedMin": "2026-07-05", "returnedMax": "2026-09-30", "lookbackDays": 7}

  async def test_leaves_a_first_sync_the_bank_had_not_finished_owed_storing_what_came(self, world: World) -> None:
    """PH 195: a read stopped at the page cap with nothing in it was stamped complete, so it was never asked for again."""
    world.results = [result(imported=0, duplicates=0, truncated=True), result(returnedMinBookingDate="2026-07-05")]
    outcome = await world.run(first_sync=True)
    assert (outcome.truncated, outcome.imported) == (True, 2)
    # The rows and balances are persisted, the first import is not completed.
    assert len(world.persist.calls) == 1
    assert "initialSync" not in world.persisted
    [(level, message, fields)] = world.log.lines
    assert level == "warn"
    assert "window is incomplete" in message
    assert (fields["connectionId"], fields["firstSync"]) == (world.connection, True)

  async def test_reports_an_incremental_sync_read_to_its_end_as_not_truncated(self, world: World) -> None:
    outcome = await world.run(lookback_days=7)
    assert (outcome.truncated, outcome.not_booked, outcome.other_currency) == (False, 0, 0)

  async def test_sums_the_entries_the_banks_sent_but_have_not_booked(self, world: World) -> None:
    world.results = [result(imported=0, duplicates=0, notBooked=2), result(notBooked=1)]
    assert (await world.run(lookback_days=7)).not_booked == 3

  async def test_sums_the_entries_set_aside_as_another_currency_than_their_account(self, world: World) -> None:
    world.results = [result(imported=0, duplicates=0, otherCurrency=4), result()]
    outcome = await world.run(lookback_days=7)
    assert (outcome.other_currency, outcome.errors) == (4, 0)

  async def test_links_instead_of_booking_over_a_completed_sie_import_sweeping_from_the_oldest_returned_date(self, world: World) -> None:
    await world.import_sie()
    world.results = [result(returnedMinBookingDate="2026-06-20")] * 2
    outcome = await world.run()
    assert world.options == {"skipAutoCategorization": True, "strategy": "longest"}
    # The fetched accounts only, from the oldest date the bank returned.
    [(args, kwargs)] = world.sweep.calls
    assert args[1:] == (world.company, world.user)
    assert kwargs == {"date_from": "2026-06-20", "date_to": "2026-10-01", "ledger_accounts": ["1930", "1931"]}
    assert (await world.session.execute(text("SELECT last_sie_sweep FROM bank_connections WHERE id = :i"), {"i": world.connection})).scalar_one() == {
      "summary": True
    }
    assert (outcome.sie_overlap, outcome.auto_matched) == (True, 3)

  async def test_stores_a_viewer_sync_raw_no_categorising_and_no_sweep(self, world: World) -> None:
    await world.import_sie()
    await world.run(raw_insert_only=True)
    assert world.options == {"skipAutoCategorization": True, "rawInsertOnly": True, "strategy": "longest"}
    assert world.sweep.calls == []

  async def test_still_persists_the_sync_when_the_sweep_fails(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any, **__: Any) -> None:
      raise RuntimeError("sweep down")

    monkeypatch.setattr(reconciliation, "run_unattended_reconciliation_sweep", down)
    await world.import_sie()
    assert (await world.run()).auto_matched == 0
    assert len(world.persist.calls) == 1

  async def test_names_the_date_every_account_is_complete_from_when_a_bank_narrowed_the_window(self, world: World) -> None:
    world.results = [result(historyNarrowed=True, effectiveFromDate=day) for day in ("2026-08-01", "2026-08-15")]
    assert (await world.run()).history_from == "2026-08-15"

  async def test_gives_up_on_a_slow_bank_with_the_initial_sync_timeout_and_persists_nothing(self, world: World) -> None:
    world.hang = True
    with pytest.raises(RuntimeError, match=INITIAL_SYNC_TIMEOUT):
      await world.run(fetch_timeout_s=0.01)
    assert world.persist.calls == []

  async def test_throws_a_fetch_failure_to_the_door_unpersisted(self, world: World) -> None:
    world.fetch_error = RuntimeError("bank down")
    with pytest.raises(RuntimeError, match="bank down"):
      await world.run()
    assert (world.persist.calls, world.events) == ([], [])


class TestTransactionSynced:
  async def test_announces_the_rows_every_account_inserted_once_read_by_their_ids_after_the_persist(self, world: World) -> None:
    first, second, third, untouched = await world.rows(4)
    world.results = [result(transactionIds=[first, second]), result(imported=1, transactionIds=[third])]
    await world.run()
    [announced] = world.events
    assert announced.type == "transaction.synced"
    assert {t["id"] for t in announced.payload.transactions} == {first, second, third}
    assert untouched not in {t["id"] for t in announced.payload.transactions}
    assert (str(announced.payload.user_id), str(announced.payload.company_id)) == (world.user, world.company)

  async def test_announces_nothing_when_no_account_inserted_a_row(self, world: World) -> None:
    await world.rows(1)
    world.results = [result(imported=0, duplicates=4, transactionIds=[])] * 2
    await world.run()
    assert world.events == []

  async def test_announces_nothing_for_a_viewer_whose_rows_are_stored_raw(self, world: World) -> None:
    world.results = [result(transactionIds=await world.rows(1))]
    await world.run(raw_insert_only=True)
    assert world.events == []

  async def test_announces_nothing_when_the_persist_refuses_the_result(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def obsolete(*_: Any) -> None:
      raise RuntimeError("obsolete")

    monkeypatch.setattr(bank_sync, "persist_bank_sync_result", obsolete)
    world.results = [result(transactionIds=await world.rows(1))]
    with pytest.raises(RuntimeError, match="obsolete"):
      await world.run()
    assert world.events == []

  async def test_announces_a_large_first_import_once(self, world: World) -> None:
    """The TS read it in chunks of 200 for the request's length; one `= ANY` read here."""
    ids = await world.rows(230)
    world.results = [result(imported=230, transactionIds=ids)]
    await world.run(accounts=[ACCOUNTS[0]])
    [announced] = world.events
    assert {t["id"] for t in announced.payload.transactions} == set(ids)

  async def test_keeps_the_sync_when_the_rows_cannot_be_read_back_logged_not_announced_not_thrown(self, world: World) -> None:
    world.results = [result(transactionIds=["not-a-uuid"])] * 2
    outcome = await world.run()
    assert outcome.imported == 4
    assert world.events == []
    [(level, message, fields)] = world.log.lines
    assert level == "warn"
    assert "not announced" in message
    assert (fields["connectionId"], fields["rows"]) == (world.connection, 2)
