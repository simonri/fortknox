"""Port of src/lib/collections/__tests__/sync.test.ts (21 cases) and sweep-hook.ts's job, and the two cases of
src/app/api/collections/sync/cron/__tests__/route.test.ts over the run itself, on the migrated database with the fake provider."""

from collections.abc import Callable, Iterator
from contextvars import Context
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import collected_payments, collection_forwarding, collections_open_case, collections_settlements, collections_sync, jobs
from api.invoices.collections_adapters.fake import FakeCollectionsAdapter, FakeCollectionsStore
from api.invoices.collections_case import apply_case_snapshot, load_case_by_id
from api.invoices.collections_port import CollectionsCallContext
from api.invoices.collections_rows import Row, insert_row, read_rows
from api.invoices.collections_stages import START_CASE_ACTIONS, WEB_ONLY_CASE_ACTIONS, pause_until_window
from api.invoices.collections_sweep_hook import SWEEP_ACTOR, schedule_collection_sweep
from api.invoices.collections_sync import (
  CONNECTION_POLL_BUDGET_MS,
  SETTLEMENT_SYNC_RESERVE_MS,
  change_feed_start,
  nightly_due,
  run_collections_sync,
  submission_retry_delay_ms,
)
from api.models.platform import CollectionCase, CollectionPaymentForward
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.fixtures.pg import insert_company
from api.tests.invoicing.collections_world import (
  ENV_OFF,
  MINUTE_MS,
  OPENED_AT,
  CaseWorld,
  create_case_world,
  handover_document,
  insert_connection,
  retryable_error,
)
from api.worker import JobQueueManager
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

MINUTE = timedelta(milliseconds=MINUTE_MS)
NO_CASES = {"released": 0, "retried": 0, "registered": 0, "changes": 0, "refreshed": 0, "failed": 0}
NO_RECONCILE = {"checked": 0, "mismatched": 0, "paused": 0, "resent": 0, "failed": 0, "complete": True}
# The first run of an installation is also its first nightly run (sweep and reconcile over no cases).
QUIET: dict[str, Any] = {
  "forwardRows": {"createdPayments": 0, "createdCredits": 0, "reverted": 0, "skipped": 0},
  "forwards": {"claimed": 0, "reported": 0, "reverted": 0, "skipped": 0, "retried": 0, "failed": 0, "leaseLost": 0},
  "sweepUpkeep": {"retried": 0, "paused": 0, "resolved": 0},
  "cases": NO_CASES,
  "nightly": {"sweep": {"cases": 0, "hits": 0, "paused": 0, "notPaused": 0, "failed": 0}, "reconcile": NO_RECONCILE},
  "reconcile": NO_RECONCILE,
  "collected": {"booked": 0, "needsReview": 0, "skipped": 0, "failed": 0, "deferred": 0},
  "settlements": {"imported": 0, "booked": 0, "needsMapping": 0, "acknowledged": 0, "bankLinked": 0, "failed": 0, "deferred": 0},
}


@dataclass
class SyncLog:
  """The sync's own error and warning lines: the error is what reaches the error tracker."""

  errors: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
  warnings: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

  def error(self, event: str, **values: Any) -> None:
    self.errors.append((event, values))

  exception = error

  def warning(self, event: str, **values: Any) -> None:
    self.warnings.append((event, values))

  def info(self, _event: str, **_values: Any) -> None: ...

  def repeats(self) -> list[dict[str, Any]]:
    return [values for event, values in self.warnings if event == "collections sync: the same parts of the run still fail"]


class Feed:
  """The Connect adapter's change feed: the pages it answers and what it was asked."""

  def __init__(self, *pages: dict[str, Any]) -> None:
    self.pages = list(pages)
    self.requests: list[Any] = []

  async def changes(self, request: Any) -> dict[str, Any]:
    self.requests.append(request)
    return self.pages.pop(0) if self.pages else {"changes": [], "next": None}


def change(seq: int, company: Any, ref: str, kind: str = "case") -> dict[str, Any]:
  return {"seq": str(seq), "companyRef": str(company), "kind": kind, "ref": ref, "changedAt": "2026-10-06T08:02:00.000Z"}


@pytest.fixture
def sync_log(monkeypatch: pytest.MonkeyPatch) -> SyncLog:
  log = SyncLog()
  monkeypatch.setattr(collections_sync, "log", log)
  return log


def sessions_on(session: AsyncSession) -> Any:
  maker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")

  class Session:
    """The run's own sessions are savepoints on the test's connection, committed as the worker commits them."""

    async def __aenter__(self) -> AsyncSession:
      self.session = maker()
      return self.session

    async def __aexit__(self, failed: Any, *_: Any) -> None:
      await (self.session.rollback() if failed else self.session.commit())
      await self.session.close()

  return Session


@pytest.fixture
def sessions(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  maker = sessions_on(session)
  for module in (collections_sync, collected_payments, collections_settlements, jobs):
    monkeypatch.setattr(module, "AsyncSessionMaker", maker)
  monkeypatch.setattr(collections_open_case, "read_archived_document", handover_document)


@dataclass
class SyncWorld:
  cases: CaseWorld

  @property
  def session(self) -> AsyncSession:
    return self.cases.session

  async def at(self, minutes: float) -> None:
    self.cases.now = OPENED_AT + minutes * MINUTE

  async def pin(self, table: str, row_id: str, **values: Any) -> None:
    """Set columns without the triggers (updated_at is the database's wall time, and a route never changes)."""
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    await self.cases.set(table, row_id, **values)
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))

  async def state(self, **values: Any) -> Row:
    if values:
      await self.session.execute(text(f"UPDATE collection_sync_state SET {', '.join(f'{k} = :{k}' for k in values)} WHERE id = 1"), values)
    [row] = await read_rows(self.session, "SELECT * FROM collection_sync_state WHERE id = 1")
    return row

  async def through_connect(self) -> None:
    await self.pin("collection_connections", (await self.cases.connection())["id"], route="connect")

  async def events(self) -> list[Row]:
    return await read_rows(self.session, "SELECT * FROM collection_case_events WHERE company_id = :c ORDER BY occurred_at", c=self.cases.company)

  async def run(self, adapter: Any = None, feed: Any = None, **options: Any) -> dict[str, Any]:
    return await run_collections_sync(
      env=ENV_OFF, now=lambda: self.cases.now, adapter_for=lambda _route: adapter or self.cases.adapter, feed_adapter=feed, **options
    )


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, sessions: None, sync_log: SyncLog) -> SyncWorld:
  return SyncWorld(await create_case_world(session, company, user.id))


class TestChangeFeedStart:
  def test_re_reads_200_positions_back_never_below_zero_from_the_start_without_a_cursor(self) -> None:
    cursors = (None, "nonsense", "150", "1000", "90071992547409930")
    assert [change_feed_start(cursor) for cursor in cursors] == [None, None, "0", "800", "90071992547409730"]


class TestSubmissionRetryDelay:
  def test_doubles_from_two_minutes_up_to_six_hours(self) -> None:
    assert [submission_retry_delay_ms(n) / MINUTE_MS for n in (1, 2, 4, 40)] == [2, 4, 16, 360]


class TestNightlyDue:
  def test_runs_on_the_first_run_of_a_night_at_most_once_in_20_hours_and_after_30_whatever_the_hour(self) -> None:
    night = datetime(2026, 10, 7, 1, 30, tzinfo=UTC)  # 03:30 in Stockholm
    day = datetime(2026, 10, 7, 12, tzinfo=UTC)
    assert nightly_due(None, day)
    assert nightly_due("2026-10-06T01:00:00+00:00", night)
    assert not nightly_due("2026-10-07T00:30:00+00:00", night)
    assert not nightly_due("2026-10-06T08:00:00+00:00", day)
    assert nightly_due("2026-10-06T05:00:00+00:00", day)


class TestStages:
  """The two cases of stages.test.ts about the rules the ledger keeps; how a stage reads is the web's."""

  def test_lets_a_pause_run_from_tomorrow_to_14_days_ahead(self) -> None:
    assert pause_until_window("2026-10-20") == ("2026-10-21", "2026-11-03")

  def test_treats_every_start_action_as_web_only(self) -> None:
    assert START_CASE_ACTIONS
    assert START_CASE_ACTIONS <= WEB_ONLY_CASE_ACTIONS


@pytest.mark.asyncio
class TestCases:
  async def test_reads_the_cases_the_change_feed_names_with_an_overlap_stores_the_cursor_and_the_stage(self, world: SyncWorld) -> None:
    opened = await world.cases.open_case()
    await world.state(cursor="1000")
    await world.at(2)
    feed = Feed(
      {"changes": [change(1001, world.cases.company, opened["id"])], "next": "1001"},
      {"changes": [change(1002, world.cases.company, "payout-1", "settlement")], "next": None},
    )
    # Read only through the feed: the safety net would also pick a case never synced.
    await world.pin("collection_cases", opened["id"], last_synced_at=world.cases.now)
    await world.through_connect()

    summary = await world.run(feed=feed)
    assert feed.requests == [{"after": "800", "limit": 500}, {"after": "1001", "limit": 500}]
    assert summary["cases"] == {**NO_CASES, "changes": 2, "refreshed": 1}
    state = await world.state()
    assert (state["cursor"], state["last_error"]) == ("1002", None)
    case = await world.cases.case(opened["id"])
    assert (case["stage"], case["sync_error"]) == ("reminder", None)
    # The provider's letter carries the move; no second row of our own.
    moves = [(e["kind"], e["stage_from"], e["stage_to"]) for e in await world.events() if e["stage_to"]]
    assert moves == [("letter", "registered", "reminder")]

  async def test_never_acts_on_a_change_that_names_another_company(self, world: SyncWorld, sync_log: SyncLog) -> None:
    opened = await world.cases.open_case()
    await world.pin("collection_cases", opened["id"], last_synced_at=OPENED_AT + 10 * MINUTE)
    await world.through_connect()
    await world.at(2)
    # Not the nightly run (which re-reads every open case on its own).
    await world.state(last_daily_at=world.cases.now)
    feed = Feed({"changes": [change(7, "someone-else", opened["id"])], "next": None})
    summary = await world.run(feed=feed)
    assert (len(feed.requests), summary["cases"]["refreshed"]) == (1, 0)
    assert ("collections change names another company; ignored", {"caseId": opened["id"]}) in sync_log.warnings
    assert (await world.cases.case(opened["id"]))["stage"] == "registered"

  async def test_never_calls_the_feed_while_no_company_has_a_connection_through_connect(self, world: SyncWorld) -> None:
    opened = await world.cases.open_case()
    await world.pin("collection_cases", opened["id"], last_synced_at=OPENED_AT + 10 * MINUTE)
    await world.at(2)
    feed = Feed()
    summary = await world.run(feed=feed)
    assert feed.requests == []
    assert (summary["cases"]["changes"], summary["cases"]["failed"]) == (0, 0)

  async def _snapshot(self, world: SyncWorld, opened: Row) -> Any:
    await world.at(3)
    return await world.cases.adapter.get_case(CollectionsCallContext(str(world.cases.company), None), {"caseRef": opened["provider_case_ref"]})

  async def test_records_the_provider_timeline_once_however_often_the_case_is_re_read(self, world: SyncWorld) -> None:
    opened = await world.cases.open_case()
    snapshot = await self._snapshot(world, opened)
    for _ in range(2):
      row = await load_case_by_id(world.session, world.cases.company, opened["id"])
      assert row is not None
      await apply_case_snapshot(world.session, row, snapshot, now=world.cases.now)
    events = await world.events()
    refs = [e["provider_event_ref"] for e in events]
    # Each letter once: the provider's row carries the stage move, no row of our own repeats it.
    assert None not in refs
    assert len(refs) == len(set(refs)) == len(snapshot["events"])
    assert [e["stage_to"] for e in events].count("reminder") == 1

  async def test_writes_a_stage_row_of_its_own_only_when_the_provider_reports_no_event_for_the_move(self, world: SyncWorld) -> None:
    opened = await world.cases.open_case()
    snapshot = await self._snapshot(world, opened)
    await apply_case_snapshot(world.session, opened, {**snapshot, "events": []}, now=world.cases.now)
    rows = [(e["kind"], e["provider_event_ref"], e["stage_from"], e["stage_to"]) for e in await world.events()]
    assert rows == [("stage", None, "registered", "reminder")]

  async def test_retries_a_timed_out_handover_with_backoff_and_completes_it_with_the_same_key(self, world: SyncWorld) -> None:
    adapter = world.cases.adapter
    adapter.open_failures.append(retryable_error())
    opened = await world.cases.open_case()
    assert opened["submission_status"] == "submitted"

    async def tried(updated: float, minutes: float) -> tuple[int, int]:
      # updated_at is the database's wall time: pin it to the fake clock.
      await world.pin("collection_cases", opened["id"], updated_at=OPENED_AT + updated * MINUTE)
      await world.at(minutes)
      cases = (await world.run())["cases"]
      return cases["retried"], cases["registered"]

    # Not yet rested.
    assert await tried(0, 1) == (0, 0)
    adapter.open_failures.append(retryable_error())
    assert await tried(0, 3) == (1, 0)
    case = await world.cases.case(opened["id"])
    assert (case["submission_status"], case["submission_attempts"]) == ("submitted", 2)
    # The second attempt rests four minutes.
    assert await tried(3, 6) == (0, 0)
    assert await tried(3, 8) == (1, 1)
    case = await world.cases.case(opened["id"])
    assert (case["submission_status"], case["submission_request"]) == ("registered", None)
    assert {request["idempotencyKey"] for request in adapter.sent("open_case")} == {opened["id"]}

  async def test_starts_no_case_work_that_could_outlive_the_run(self, world: SyncWorld) -> None:
    world.cases.adapter.open_failures.append(retryable_error())
    opened = await world.cases.open_case()
    await world.pin("collection_cases", opened["id"], updated_at=OPENED_AT)
    await world.at(10)
    summary = await world.run(budget_ms=100_000)
    assert summary["cases"] == NO_CASES
    assert len(world.cases.adapter.sent("open_case")) == 1

  async def test_releases_a_reservation_that_never_reached_the_provider(self, world: SyncWorld) -> None:
    connection = await world.cases.connection()
    reservation = {"company_id": str(world.cases.company), "invoice_id": world.cases.invoice, "connection_id": connection["id"]}
    opened = await world.cases.open_case()
    values = {key: opened[key] for key in ("origin", "start_step", "claim_amount", "bank_check", "opened_by", "opened_at")}
    await world.session.execute(text("DELETE FROM collection_cases"))
    await insert_row(
      world.session, CollectionCase, {**values, **reservation, "submission_status": "preparing", "updated_at": (OPENED_AT - 20 * MINUTE).isoformat()}
    )
    assert (await world.run())["cases"]["released"] == 1
    assert await read_rows(world.session, "SELECT id FROM collection_cases") == []

  async def test_re_reads_sandbox_cases_on_the_fake_provider_every_few_minutes_without_a_feed(self, world: SyncWorld) -> None:
    opened = await world.cases.open_case()
    await world.at(6)
    await world.pin("collection_cases", opened["id"], last_synced_at=OPENED_AT)
    assert (await world.run())["cases"]["refreshed"] == 1
    case = await world.cases.case(opened["id"])
    assert (case["stage"], case["decision_kind"]) == ("awaiting_decision", "approve_collection_notice")

  async def test_a_case_with_a_real_provider_waits_a_day_for_the_safety_net(self, world: SyncWorld) -> None:
    opened = await world.cases.open_case()
    await world.through_connect()
    await world.pin("collection_cases", opened["id"], last_synced_at=OPENED_AT)
    await world.state(last_daily_at=OPENED_AT)
    await world.at(23 * 60)
    assert (await world.run())["cases"]["refreshed"] == 0
    await world.at(24 * 60 + 1)
    assert (await world.run())["cases"]["refreshed"] == 1

  async def test_keeps_the_reserve_for_the_settlement_work(self, world: SyncWorld, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    """With only the reserve left, the cases wait and the payouts go on."""
    opened = await world.cases.open_case()
    await world.at(6)
    await world.pin("collection_cases", opened["id"], last_synced_at=OPENED_AT)
    connection = await world.cases.connection()
    voucher = await posted_entry(world.session, world.cases.company, user)
    await world.session.execute(text("SET LOCAL session_replication_role = replica"))
    await world.session.execute(
      text("""
        INSERT INTO collection_settlements (company_id, connection_id, provider_settlement_ref, payment_date, amount, currency, status,
                                            journal_entry_id, booked_at, provider_status_ok)
        VALUES (:c, CAST(:n AS uuid), '7731', :day, 100, 'SEK', 'booked', :je, :at, true)
      """),
      {"c": world.cases.company, "n": connection["id"], "day": date(2026, 10, 1), "je": voucher, "at": world.cases.now},
    )
    await world.session.execute(text("SET LOCAL session_replication_role = origin"))

    async def marked(_ctx: Any, _request: Any) -> None:
      return None

    # The fake provider never pays out; this one takes the booked mark.
    monkeypatch.setattr(world.cases.adapter, "mark_settlement_booked", marked)
    summary = await world.run(budget_ms=SETTLEMENT_SYNC_RESERVE_MS, clock=lambda: 0)
    assert summary["cases"]["refreshed"] == 0
    assert (summary["settlements"]["acknowledged"], summary["settlements"]["deferred"]) == (1, 0)

  async def test_records_a_failed_read_on_the_case_and_keeps_going(self, world: SyncWorld, sync_log: SyncLog, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = await world.cases.open_case()
    await world.at(6)
    await world.pin("collection_cases", opened["id"], last_synced_at=None)

    async def broken(*_: Any) -> Any:
      raise retryable_error()

    monkeypatch.setattr(world.cases.adapter, "get_case", broken)
    assert (await world.run())["cases"]["failed"] == 1
    case = await world.cases.case(opened["id"])
    assert (case["sync_error"], case["stage"], case["is_open"]) == ("CONNECTOR_UNREACHABLE", "registered", True)
    # One case's failure is on its own row and retried there: not an alert.
    assert sync_log.errors == []


@pytest.mark.asyncio
class TestTheConnectionPollInsideTheRunBudget:
  @dataclass
  class Poll:
    companies: list[str]
    polled: list[str] = field(default_factory=list)
    ms: float = 0

  @pytest_asyncio.fixture
  async def poll(self, world: SyncWorld, user: User, monkeypatch: pytest.MonkeyPatch) -> Poll:
    """Three activations under way, each poll taking 30 s of the run's clock."""
    companies = [await insert_company(world.session, user.id, name=name) for name in "abc"]
    for index, company in enumerate(companies):
      await insert_connection(world.session, company, user.id, state="connecting", activated_at=None, updated_at=OPENED_AT + index * MINUTE)
    poll = self.Poll([str(company) for company in companies])

    async def connection(ctx: CollectionsCallContext) -> Any:
      poll.polled.append(ctx.company_id)
      poll.ms += 30_000
      # What the read answers does not matter here: the poll counts it either way.
      raise retryable_error()

    monkeypatch.setattr(world.cases.adapter, "connection", connection)
    return poll

  async def test_checks_its_slice_of_the_run_before_each_connection_and_leaves_the_rest_to_the_next_run(self, world: SyncWorld, poll: Poll) -> None:
    summary = await world.run(clock=lambda: poll.ms)
    # 0 s and 30 s are inside the 45 s slice; at 60 s the third waits.
    assert CONNECTION_POLL_BUDGET_MS == 45_000
    # The longest unpolled first; the third is first in line next run.
    assert poll.polled == poll.companies[:2]
    assert (summary["polled"], summary["failed"], summary["pollNotReached"]) == (2, 2, 1)

  async def test_counts_the_budget_from_the_start_of_the_job_not_from_after_the_poll(self, world: SyncWorld, poll: Poll) -> None:
    # The job had already run for a minute when the sync started.
    summary = await world.run(clock=lambda: poll.ms, started_at_ms=-60_000)
    assert poll.polled == []
    assert (summary["polled"], summary["pollNotReached"]) == (0, 3)


@pytest.mark.asyncio
class TestTheNightlySweepAndReconcile:
  @pytest.fixture
  def reconcile(self, monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Whether making sure of the forward rows fails."""
    real = collections_sync.reconcile_collection_forwards

    async def boom(_session: Any) -> Any:
      raise RuntimeError("boom")

    return lambda fails: monkeypatch.setattr(collections_sync, "reconcile_collection_forwards", boom if fails else real)

  async def test_pauses_a_case_over_an_unbooked_bank_row_reconciles_and_marks_the_night_done(self, world: SyncWorld) -> None:
    opened = await world.cases.open_case()
    await world.at(30)
    await world.cases.bank_row(reference="20261042")
    summary = await world.run()
    sweep, reconcile = summary["nightly"]["sweep"], summary["nightly"]["reconcile"]
    assert (sweep["cases"], sweep["hits"], sweep["paused"]) == (1, 1, 1)
    assert (reconcile["checked"], reconcile["mismatched"], reconcile["complete"]) == (1, 0, True)
    case = await world.cases.case(opened["id"])
    assert (case["stage"], case["paused_by_sweep"]) == ("paused", True)
    assert datetime.fromisoformat((await world.state())["last_daily_at"]) == world.cases.now

    # The next run is not a nightly one: only flagged cases are compared again.
    await world.at(40)
    after = await world.run()
    assert after["nightly"] is None
    assert after["reconcile"]["checked"] == 0

  async def test_makes_sure_of_the_forward_rows_before_the_drain_and_keeps_going_when_that_fails(
    self, world: SyncWorld, sync_log: SyncLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await world.cases.open_case()
    order: list[str] = []

    async def reconcile(_session: Any) -> Any:
      order.append("reconcile")
      raise RuntimeError("boom")

    async def claim(*_: Any) -> list[Any]:
      order.append("claim")
      return []

    monkeypatch.setattr(collections_sync, "reconcile_collection_forwards", reconcile)
    monkeypatch.setattr(collection_forwarding, "claim_collection_forwards", claim)
    summary = await world.run()
    assert order[:2] == ["reconcile", "claim"]
    assert summary["forwardRows"] == QUIET["forwardRows"]
    part = "forward reconcile"
    assert sync_log.errors == [("collections sync: parts of the run failed", {"parts": [part], "newlyFailing": [part], "errors": [f"{part}: boom"]})]

  async def test_reports_a_part_as_an_error_when_it_starts_failing_and_as_a_warning_while_it_keeps_failing(
    self, world: SyncWorld, sync_log: SyncLog, reconcile: Callable[[bool], None]
  ) -> None:
    await world.cases.open_case()
    reconcile(True)
    await world.run()
    assert len(sync_log.errors) == 1
    # The parts are what the next run compares against.
    assert (await world.state())["last_error"] == "parts=forward reconcile; boom"

    await world.run()
    assert len(sync_log.errors) == 1
    assert [(r["parts"], r["newlyFailing"]) for r in sync_log.repeats()] == [(["forward reconcile"], [])]

    # Another part failed last time, this one did not: it is new.
    await world.state(last_error="parts=settlements; payout import down")
    await world.run()
    assert [values["newlyFailing"] for _, values in sync_log.errors[1:]] == [["forward reconcile"]]

    # Once it runs again, nothing is stored, and a later failure is new again.
    reconcile(False)
    await world.run()
    assert (await world.state())["last_error"] is None
    assert len(sync_log.errors) == 2

  async def test_names_the_nightly_and_the_ordinary_reconcile_as_one_part(self, world: SyncWorld, sync_log: SyncLog) -> None:
    """One that keeps failing is not new again after each night."""
    await world.cases.open_case()
    await world.session.execute(text("ALTER TABLE collection_cases RENAME COLUMN submission_status TO cases_down"))
    # A nightly run: the full reconcile fails with the rest.
    assert (await world.run())["nightly"] is not None
    assert len(sync_log.errors) == 1
    parts = str((await world.state())["last_error"]).removeprefix("parts=").split(";")[0].split("|")
    assert {"nightly sweep", "reconcile"} <= set(parts)

    # An ordinary run after it: the same reconcile part, still failing.
    await world.state(last_daily_at=world.cases.now)
    await world.at(10)
    assert (await world.run())["nightly"] is None
    assert len(sync_log.errors) == 1
    assert "reconcile" in sync_log.repeats()[0]["parts"]

  async def test_says_nothing_at_error_level_when_every_part_ran(self, world: SyncWorld, sync_log: SyncLog) -> None:
    await world.run()
    assert (sync_log.errors, sync_log.warnings) == ([], [])


class Stopped(BaseException):
  """The job is stopped: a worker shutdown or the actor's time limit, which no `except Exception` catches."""


@pytest.mark.asyncio
class TestARunStoppedOnTheSecondCase:
  """What the ledger recorded about the first case stands, as each of Accounted's writes was a request of its own."""

  @pytest_asyncio.fixture
  async def opened(self, world: SyncWorld, user: User) -> list[str]:
    """A case in each of two companies."""
    other = await create_case_world(world.session, await insert_company(world.session, user.id, name="b"), user.id)
    other.adapter = world.cases.adapter
    self.worlds = (world.cases, other)
    cases = [(await each.open_case())["id"] for each in self.worlds]
    await world.at(30)
    return sorted(cases)

  async def rows(self, world: SyncWorld, sql: str) -> list[Row]:
    return await read_rows(world.session, sql)

  @staticmethod
  def stop_on_second(world: SyncWorld, monkeypatch: pytest.MonkeyPatch, operation: str) -> list[str]:
    """The provider answers the first call; the run is stopped during the second."""
    adapter = world.cases.adapter
    answer = getattr(adapter, operation)
    called: list[str] = []

    async def stopping(ctx: Any, request: Any) -> Any:
      called.append(request["caseRef"])
      if len(called) == 2:
        raise Stopped
      return await answer(ctx, request)

    monkeypatch.setattr(adapter, operation, stopping)
    return called

  async def assert_first_paused(self, world: SyncWorld, called: list[str], second: tuple[str, int]) -> None:
    cases = {c["provider_case_ref"]: c for c in await self.rows(world, "SELECT * FROM collection_cases")}
    first, stopped = (cases[ref] for ref in called)
    assert (first["stage"], first["paused_by_sweep"], first["pause_reason"]) == ("paused", True, "possible_payment")
    assert stopped["paused_by_sweep"] is False
    hits = {h["case_id"]: (h["pause_state"], h["pause_attempts"]) for h in await self.rows(world, "SELECT * FROM collection_sweep_hits")}
    assert hits[first["id"]][0] == "paused"
    # Recorded before the call, so the next run's upkeep tries the pause again with the same key.
    assert hits[stopped["id"]] == second
    events = await self.rows(world, "SELECT * FROM collection_case_events WHERE kind = 'possible_payment' AND label = 'paused'")
    assert [e["case_id"] for e in events] == [first["id"]]

  async def test_keeps_the_first_cases_hit_and_pause_in_the_nightly_sweep(self, world: SyncWorld, opened: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    for each in self.worlds:
      await each.bank_row(reference="20261042")
    called = self.stop_on_second(world, monkeypatch, "case_action")
    with pytest.raises(Stopped):
      await world.run()
    await self.assert_first_paused(world, called, ("pending", 0))

  async def test_keeps_the_first_cases_pause_in_the_upkeep(self, world: SyncWorld, opened: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    for each in self.worlds:
      await each.bank_row(reference="20261042")
    world.cases.adapter.failures = [retryable_error(), retryable_error()]
    assert (await world.run())["nightly"]["sweep"]["failed"] == 2
    for hit in await self.rows(world, "SELECT id FROM collection_sweep_hits"):
      await world.pin("collection_sweep_hits", hit["id"], updated_at=OPENED_AT)
    called = self.stop_on_second(world, monkeypatch, "case_action")
    with pytest.raises(Stopped):
      await world.run()
    await self.assert_first_paused(world, called, ("failed", 1))

  async def test_keeps_the_first_cases_resend_in_the_reconcile(self, world: SyncWorld, opened: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    for each in self.worlds:
      [case] = await read_rows(world.session, "SELECT id, company_id FROM collection_cases WHERE company_id = :c", c=each.company)
      report = {"kind": "payment", "status": "forwarded", "amount": 250, "request_amount": 250, "sent_amount": 250, "payment_date": "2026-10-05"}
      ids = {"company_id": case["company_id"], "case_id": case["id"], "invoice_payment_id": str(uuid4())}
      sent = (world.cases.now - timedelta(days=2)).isoformat()
      await insert_row(world.session, CollectionPaymentForward, {**ids, **report, "forwarded_at": sent})

    async def no_forward_rows(_session: Any) -> dict[str, int]:
      # The reports' payments are made up: this would take them back.
      return dict.fromkeys(("created_payments", "created_credits", "reverted", "skipped"), 0)

    monkeypatch.setattr(collections_sync, "reconcile_collection_forwards", no_forward_rows)
    self.stop_on_second(world, monkeypatch, "register_payment")
    with pytest.raises(Stopped):
      await world.run()
    resent = {f["case_id"]: f["resent_at"] for f in await self.rows(world, "SELECT case_id, resent_at FROM collection_payment_forwards")}
    # The reconcile takes the cases by id.
    first, stopped = opened
    assert resent[first] is not None
    assert resent[stopped] is None


@pytest.mark.asyncio
class TestTheCron:
  """The run as the job starts it: its own adapters, clock and environment."""

  @pytest.fixture
  def adapter(self, sessions: None, monkeypatch: pytest.MonkeyPatch) -> FakeCollectionsAdapter:
    adapter = FakeCollectionsAdapter(store=FakeCollectionsStore())
    monkeypatch.setattr("api.invoices.collections_service_deps.collections_adapter_for", lambda _route: adapter)
    monkeypatch.setattr("api.invoices.collections_connection_service.collections_adapter_for", lambda _route: adapter)
    # No connector key: no change feed.
    monkeypatch.setattr(collections_sync, "get_registered_collections_adapter", lambda _route: None)
    return adapter

  @staticmethod
  async def connection(session: AsyncSession, company: UUID, user: User) -> Row:
    [row] = await read_rows(session, "SELECT * FROM collection_connections WHERE company_id = :c", c=company)
    return row

  async def test_polls_only_activations_that_reached_the_provider_and_records_the_run(
    self, session: AsyncSession, company: UUID, user: User, adapter: FakeCollectionsAdapter
  ) -> None:
    sent = datetime(2026, 10, 4, 8, tzinfo=UTC)
    # Sent, waiting at the provider: polled. The fake reads an unseen handle as active.
    await insert_connection(
      session,
      company,
      user.id,
      state="connecting",
      sub_status="in_review",
      connection_handle="fake-connection-unseen",
      submitted_at=sent,
      activated_at=None,
      updated_at=sent,
    )
    # Consent only: nothing at the provider to read.
    other = await insert_company(session, user.id)
    await insert_connection(session, other, user.id, state="connecting", sub_status="not_started", connection_handle=None, activated_at=None, updated_at=sent)
    assert await jobs.run_collections_sync_cron() == {"polled": 1, "changed": 1, "failed": 0, "pollNotReached": 0, **QUIET}
    polled = await self.connection(session, company, user)
    assert (polled["state"], polled["sub_status"], polled["health"]) == ("active", None, "ok")
    untouched = await self.connection(session, other, user)
    assert (untouched["state"], untouched["sub_status"]) == ("connecting", "not_started")
    [state] = await read_rows(session, "SELECT * FROM collection_sync_state")
    assert state["last_run_at"]

  async def test_records_a_failing_company_on_its_own_row_and_keeps_going(
    self, session: AsyncSession, company: UUID, user: User, adapter: FakeCollectionsAdapter, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_connection(
      session, company, user.id, state="connecting", sub_status="in_review", submitted_at=datetime(2026, 10, 4, 8, tzinfo=UTC), activated_at=None
    )

    async def down(_ctx: Any) -> Any:
      raise retryable_error()

    monkeypatch.setattr(adapter, "connection", down)
    assert await jobs.run_collections_sync_cron() == {"polled": 1, "changed": 0, "failed": 1, "pollNotReached": 0, **QUIET}
    row = await self.connection(session, company, user)
    assert (row["health"], row["failures_in_row"], row["last_error_code"]) == ("degraded", 1, "CONNECTOR_UNREACHABLE")
    [state] = await read_rows(session, "SELECT * FROM collection_sync_state")
    assert state["last_error"] == str(retryable_error())


class TestScheduleCollectionSweep:
  @pytest.fixture
  def queue(self) -> Iterator[JobQueueManager]:
    yield JobQueueManager.set()
    JobQueueManager.close()

  def test_queues_the_batchs_rows_for_the_company_and_nothing_without_either(self, queue: JobQueueManager) -> None:
    company, row = uuid4(), str(uuid4())
    schedule_collection_sweep(company, [row])
    schedule_collection_sweep(None, [row])
    schedule_collection_sweep(company, [])
    assert [(actor, args) for actor, args, _, _ in queue._enqueued_jobs] == [(SWEEP_ACTOR, (str(company), [row]))]

  def test_does_nothing_outside_a_request(self) -> None:
    Context().run(schedule_collection_sweep, uuid4(), [str(uuid4())])

  @pytest.mark.asyncio
  async def test_the_job_pauses_the_case_an_imported_row_may_have_paid(self, world: SyncWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = await world.cases.open_case()
    monkeypatch.setattr("api.invoices.collections_service_deps.collections_adapter_for", lambda _route: world.cases.adapter)
    row = await world.cases.bank_row(amount=Decimal(1250), reference="20261042")
    await jobs.sweep_imported_rows(str(uuid4()), [row])
    assert (await world.cases.case(opened["id"]))["paused_by_sweep"] is False
    await jobs.sweep_imported_rows(str(world.cases.company), [row])
    assert (await world.cases.case(opened["id"]))["paused_by_sweep"] is True

  @pytest.mark.asyncio
  async def test_a_sweep_that_fails_is_left_to_the_nightly_run(self, sessions: None, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Any] = []

    async def fails(deps: Any, *, company_id: Any, transaction_ids: Any) -> Any:
      asked.append((company_id, transaction_ids, deps.budget_ms))
      raise RuntimeError("boom")

    monkeypatch.setattr(jobs, "sweep_collection_payments", fails)
    company = str(uuid4())
    await jobs.sweep_imported_rows(company, ["row"])
    assert asked == [(company, ["row"], 60_000)]
