"""The collections sync run (port of src/lib/collections/sync.ts), every ten minutes from the invoices.collections_sync job.

Nothing here is start work: it reads what the company already sent and finishes what it already started, so it runs whatever the start
gates say. A failing company or case never stops the run; its failure lands on its own row.

  1. Connections whose activation is under way are polled.
  2. Case reservations that never reached the provider (preparing, older than a quarter of an hour: the request died before the call)
     are released.
  3. Submitted cases (the call timed out or failed retryably) are retried with the exact same request and key.
  4. The Connect change feed is read with an overlap and every case it names is re-read; processing a change twice is harmless. Only
     once some company has a connection through Connect: a dark installation never calls it.
  5. Safety net: an open case not read for 24 hours is re-read anyway; a sandbox case on the fake provider, which has no feed, every few
     minutes.

Before the case work, the forward rows the payment writers should have written are made sure of (collection_reconcile.py) and the payment
and credit-note forwards waiting in the outbox are reported (collection_forwarding.py), within their own slice of the run: a customer who
paid must reach the provider before anything else. Then the bank sweep's open hits are kept up (a failed pause is tried again; a booked
bank row answers its hit).

After the case work, once a night: the full payment-candidate sweep over every open case (collections_bank_sweep.py) and the per-case
reconcile against the provider (collections_reconcile.py). On the other runs only the cases the reconcile already flagged are compared
again, so a fixed difference clears quickly.

Last, the money the provider collected: collected payments are booked for the companies that turned automatic booking on
(collected_payments.py), payouts booked but not yet acknowledged are told to the provider, and once a night every connection's payouts are
imported and, where the company turned it on, booked (collections_settlements.py).

Opens its own sessions: one per part, and one per connection and case, so one that fails takes nothing else with it. The parts that go
through many cases on one session (the drain, the sweep, its upkeep, the reconcile) commit after each case.
"""

import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from types import EllipsisType
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db import DBContext, set_session_context
from api.common.observability.redact import iso_string
from api.invoices.collected_payments import auto_book_collected_payments
from api.invoices.collection_forwarding import ForwardDrainDeps, ForwardDrainSummary, drain_collection_forwards
from api.invoices.collection_reconcile import reconcile_collection_forwards
from api.invoices.collections_adapters import ensure_collections_adapters
from api.invoices.collections_adapters.connector import COLLECTIONS_DEFAULT_TIMEOUT_MS, COLLECTIONS_LONG_TIMEOUT_MS
from api.invoices.collections_bank_sweep import SweepDeps, sweep_collection_payments, sweep_upkeep
from api.invoices.collections_connection_service import ConnectionServiceDeps, refresh_row
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_flags import CollectionsEnv, read_collections_env
from api.invoices.collections_open_case import retry_submitted_case
from api.invoices.collections_port import CollectionsAdapter
from api.invoices.collections_reconcile import ReconcileDeps, reconcile_cases
from api.invoices.collections_registry import get_registered_collections_adapter
from api.invoices.collections_rows import Row, failure_text, read_row, read_rows, table_of, update_rows
from api.invoices.collections_service_deps import AdapterFor
from api.invoices.collections_settlements import SettlementServiceDeps, run_settlement_sync
from api.invoices.invoice_collection import refresh_case
from api.models.platform import CollectionSyncState
from api.worker import AsyncSessionMaker

log = structlog.get_logger("collections/sync")

_STATE = table_of(CollectionSyncState)
_STOCKHOLM = ZoneInfo("Europe/Stockholm")

SYNC_CONNECTION_BATCH = 200
"""Rows polled per run: far more than any realistic number of activations in review at once."""

STALE_PREPARING_MS = 15 * 60_000
"""A reservation older than this never reached the provider (the handover request itself lives 150 s)."""

SUBMITTED_RETRY_AFTER_MS = 2 * 60_000
"""A submitted case is retried once it has rested this long, doubling per attempt up to the cap."""
SUBMITTED_RETRY_MAX_MS = 6 * 3_600_000

SYNC_CASE_BATCH = 100
"""Cases retried or re-read per run, per kind."""

CHANGES_OVERLAP = 200
"""The change feed is re-read from this many positions back (Connect's commit lag lets rows land out of order)."""
CHANGES_PAGE = 500
CHANGES_MAX_PAGES = 10

CASE_SAFETY_NET_MS = 24 * 3_600_000
"""The safety net: an open case is re-read at least this often."""
FAKE_CASE_REFRESH_MS = 2 * 60_000
"""Fake (sandbox) cases have no feed and move in minutes."""

SYNC_RUN_BUDGET_MS = 270_000
"""The run stops starting case work once the next call could no longer end inside the job's time limit (300 s): a handover retry may wait
130 s for Connect, a read 30 s. What is left waits for the next run."""

CONNECTION_POLL_BUDGET_MS = 45_000
"""The slice of the run the connection poll may use, counted from the start of the run and checked before each connection (one read can
wait 30 s at the provider), so the forwards a customer's payment waits on are never behind it. A connection it does not reach is polled by
the next run, which takes the longest unpolled first."""

FORWARD_SYNC_BUDGET_MS = 60_000
"""The slice of the run the forwards drain may use before the case work starts."""

SETTLEMENT_SYNC_RESERVE_MS = 45_000
"""The slice of the run kept for the settlement work (collected payments and payouts, an obligation path): the case work, the sweep and
the reconcile before it stop this much early, so a large nightly reconcile can never starve the payout import night after night."""

NIGHTLY_FROM_HOUR = 1
"""The nightly part runs on the first run after this local hour..."""
NIGHTLY_UNTIL_HOUR = 6
NIGHTLY_MIN_INTERVAL_MS = 20 * 3_600_000
"""...at most once in this long, and at the latest after NIGHTLY_MAX_INTERVAL_MS whatever the hour."""
NIGHTLY_MAX_INTERVAL_MS = 30 * 3_600_000

_FAILED_PARTS_MARK = "parts="
"""How last_error names the parts that failed in its run: `parts=a|b; <last message>`."""

_NO_RECONCILE = {"checked": 0, "mismatched": 0, "paused": 0, "resent": 0, "failed": 0, "complete": True}


def _wall_clock_ms() -> float:
  return time.time() * 1000


def submission_retry_delay_ms(attempts: int) -> int:
  """How long a submitted case rests before the next retry: 2, 4, 8 ... minutes, at most six hours."""
  doublings = min(max(attempts - 1, 0), 16)
  return int(min(SUBMITTED_RETRY_AFTER_MS * 2**doublings, SUBMITTED_RETRY_MAX_MS))


def nightly_due(last_daily_at: str | None, now: datetime) -> bool:
  """Whether the nightly sweep and reconcile are due."""
  if not last_daily_at:
    return True
  since = (now - datetime.fromisoformat(last_daily_at)).total_seconds() * 1000
  if since < NIGHTLY_MIN_INTERVAL_MS:
    return False
  return since >= NIGHTLY_MAX_INTERVAL_MS or NIGHTLY_FROM_HOUR <= now.astimezone(_STOCKHOLM).hour < NIGHTLY_UNTIL_HOUR


def _position(cursor: str | None) -> int | None:
  return int(cursor) if cursor and cursor.isascii() and cursor.isdigit() else None


def change_feed_start(cursor: str | None) -> str | None:
  """The cursor to read the feed after: the stored one minus the overlap, never below zero; None from the start."""
  position = _position(cursor)
  return None if position is None else str(max(position - CHANGES_OVERLAP, 0))


@dataclass(frozen=True, slots=True)
class _RunFailure:
  """One failure in a run. `row` marks a failure of one case or connection, which lands on its own row and is retried there; the rest
  are a whole part of the run failing."""

  part: str
  message: str
  row: bool


@asynccontextmanager
async def _session(company_id: str | None = None) -> AsyncIterator[AsyncSession]:
  """A session of the run's own, for one company or (None) across them, committed at the end."""
  async with AsyncSessionMaker() as session:
    await set_session_context(session, DBContext(company_id=UUID(company_id) if company_id else None, actor_type="cron"))
    yield session


async def _in_company[T](company_id: str, run: Callable[[AsyncSession], Awaitable[T]]) -> T:
  """`run` in a session of its own. What it recorded about a provider failure stands when it raises that failure again."""
  async with _session(company_id) as session:
    try:
      return await run(session)
    except CollectionsError as error:
      failure = error
  raise failure


@dataclass(slots=True)
class _Run:
  env: CollectionsEnv
  clock: Callable[[], float]
  budget_ms: float
  started: float
  now: Callable[[], datetime] | None
  adapter_for: AdapterFor | None
  feed_adapter: CollectionsAdapter | None | EllipsisType
  failures: list[_RunFailure] = field(default_factory=list)

  def current(self) -> datetime:
    return self.now() if self.now else datetime.now(UTC)

  def ago(self, ms: float) -> str:
    return iso_string(self.current() - timedelta(milliseconds=ms))

  def left(self) -> float:
    return max(0, self.budget_ms - (self.clock() - self.started))

  def before_settlements(self) -> float:
    return max(0, self.left() - SETTLEMENT_SYNC_RESERVE_MS)

  def poll_out_of_time(self) -> bool:
    return self.clock() - self.started >= min(CONNECTION_POLL_BUDGET_MS, self.budget_ms)

  async def guarded[T](self, part: str, fallback: T, run: Callable[[], Awaitable[T]]) -> T:
    """Run one part of the sync; its failure is recorded and never stops the rest."""
    try:
      return await run()
    except Exception as error:
      message = failure_text(error)
      self.failures.append(_RunFailure(part, message, row=False))
      log.warning(f"collections {part} failed", error=message)
      return fallback

  def sweep_deps(self, session: AsyncSession, budget_ms: float | None = None) -> SweepDeps:
    return SweepDeps(session=session, now=self.current, adapter_for=self.adapter_for, log=log, clock=self.clock, budget_ms=budget_ms)


async def run_collections_sync(
  *,
  started_at_ms: float | None = None,
  env: CollectionsEnv | None = None,
  now: Callable[[], datetime] | None = None,
  adapter_for: AdapterFor | None = None,
  feed_adapter: CollectionsAdapter | None | EllipsisType = ...,
  clock: Callable[[], float] = _wall_clock_ms,
  budget_ms: float = SYNC_RUN_BUDGET_MS,
) -> dict[str, Any]:
  """runCollectionsSync. The budget counts wall-clock milliseconds on `clock` (independent of `now`, which tests freeze) from
  `started_at_ms`, when the job started: the connection poll is inside it. `feed_adapter` is the installation's Connect adapter for the
  change feed, by default the registered one; `adapter_for` overrides the adapter lookup.

  Answers {polled, changed, failed, pollNotReached (connections due for a poll that the poll's time slice did not reach), forwardRows,
  forwards, sweepUpkeep, cases, nightly (None when the nightly part did not run this time), reconcile, collected, settlements}."""
  run = _Run(
    env=env if env is not None else read_collections_env(),
    clock=clock,
    budget_ms=budget_ms,
    started=started_at_ms if started_at_ms is not None else clock(),
    now=now,
    adapter_for=adapter_for,
    feed_adapter=feed_adapter,
  )
  connections = await _poll_connections(run)
  forward_rows = await run.guarded("forward reconcile", dict.fromkeys(("createdPayments", "createdCredits", "reverted", "skipped"), 0), _reconcile_forward_rows)
  forwards = await run.guarded("forwards drain", _forwards_wire(ForwardDrainSummary()), lambda: _drain_forwards(run))
  upkeep = await run.guarded("sweep upkeep", {"retried": 0, "paused": 0, "resolved": 0}, lambda: _sweep_upkeep(run))
  cases = await _CaseSync(run, budget_ms=run.before_settlements()).run_all()

  # Once a night: every open case against the bank and against the provider.
  nightly: dict[str, Any] | None = None
  if nightly_due(await _read_last_daily_at(), run.current()):
    no_sweep = dict.fromkeys(("cases", "hits", "paused", "notPaused", "failed"), 0)
    sweep, swept = await run.guarded("nightly sweep", (no_sweep, False), lambda: _nightly_sweep(run))
    # One part name with the other runs' reconcile: a reconcile that keeps failing is one part that keeps failing, not a new one once a
    # night.
    reconcile = await run.guarded("reconcile", {**_NO_RECONCILE, "complete": False}, lambda: _reconcile(run, only_mismatched=False))
    nightly = {"sweep": sweep, "reconcile": reconcile}
    if swept and reconcile["complete"]:
      await _write_state("collection_sync_state last_daily_at update failed", last_daily_at=iso_string(run.current()))
  else:
    reconcile = await run.guarded("reconcile", dict(_NO_RECONCILE), lambda: _reconcile(run, only_mismatched=True))

  # The settlement work spends what is left of the run (at least the reserve, unless the run itself overran).
  collected = await run.guarded(
    "collected payments",
    dict.fromkeys(("booked", "needsReview", "skipped", "failed", "deferred"), 0),
    lambda: auto_book_collected_payments(budget_ms=run.left() // 2, clock=clock, log=log, **({"now": now()} if now else {})),
  )
  settlements = await run.guarded(
    "settlements",
    dict.fromkeys(("imported", "booked", "needsMapping", "acknowledged", "bankLinked", "failed", "deferred"), 0),
    lambda: run_settlement_sync(
      import_all=nightly is not None,
      budget_ms=run.left(),
      clock=clock,
      log=log,
      deps=SettlementServiceDeps(now=now() if now else None, adapter_for=adapter_for),
    ),
  )
  await _record_run(run)
  return {
    **connections,
    "forwardRows": forward_rows,
    "forwards": forwards,
    "sweepUpkeep": upkeep,
    "cases": cases,
    "nightly": nightly,
    "reconcile": reconcile,
    "collected": collected,
    "settlements": settlements,
  }


async def _record_run(run: _Run) -> None:
  """Each part's failure is caught so the others still run. A part that starts failing is an error, once: the parts that failed are kept
  in last_error (which nothing else reads), and while the same parts keep failing run after run (a provider outage is 144 runs a day) it
  stays a warning. A single case's or connection's failure is not a part: it is on its own row and retried there."""
  part_failures = [failure for failure in run.failures if not failure.row]
  failed_parts = sorted({failure.part for failure in part_failures})
  failed_before = await _read_failed_parts()
  newly_failing = [part for part in failed_parts if part not in failed_before]
  if part_failures:
    last_error: str | None = f"{_FAILED_PARTS_MARK}{'|'.join(failed_parts)}; {part_failures[-1].message}"
  else:
    last_error = run.failures[-1].message if run.failures else None
  await _write_state("collection_sync_state update failed", last_run_at=iso_string(run.current()), last_error=last_error)
  if not failed_parts:
    return
  report: dict[str, Any] = {
    "parts": failed_parts,
    "newlyFailing": newly_failing,
    "errors": [f"{failure.part}: {failure.message}"[:300] for failure in part_failures],
  }
  if newly_failing:
    log.error("collections sync: parts of the run failed", **report)
  else:
    log.warning("collections sync: the same parts of the run still fail", **report)


# ── collection_sync_state, the run's one row ─────────────────────────────────────────────────────────────────


async def _read_state(session: AsyncSession) -> Row:
  return await read_row(session, "SELECT cursor, last_error, last_daily_at FROM collection_sync_state WHERE id = 1") or {}


async def _write_state(failure: str, **values: Any) -> None:
  try:
    async with _session() as session:
      await update_rows(session, CollectionSyncState, values, _STATE.c.id == 1)
  except Exception as error:
    log.warning(failure, error=failure_text(error))


async def _read_failed_parts() -> set[str]:
  """The parts that failed in the previous run, from its last_error. Empty when none did, or when it cannot be read: a part then reads as
  newly failing, which errs on the side of saying it."""
  try:
    async with _session() as session:
      stored = (await _read_state(session)).get("last_error") or ""
  except Exception as error:
    log.warning("collection_sync_state lookup failed", error=failure_text(error))
    return set()
  if not stored.startswith(_FAILED_PARTS_MARK):
    return set()
  return set(filter(None, stored.removeprefix(_FAILED_PARTS_MARK).partition(";")[0].split("|")))


async def _read_last_daily_at() -> str | None:
  try:
    async with _session() as session:
      return (await _read_state(session)).get("last_daily_at")
  except Exception as error:
    log.warning("collection_sync_state lookup failed", error=failure_text(error))
    return iso_string(datetime.now(UTC))


# ── The parts ────────────────────────────────────────────────────────────────────────────────────────────────


async def _poll_connections(run: _Run) -> dict[str, int]:
  async with _session() as session:
    due = await read_rows(
      session,
      """
      SELECT * FROM (SELECT * FROM collection_connections WHERE state = 'connecting' ORDER BY updated_at LIMIT :limit) connecting
       WHERE connection_handle IS NOT NULL OR submitted_at IS NOT NULL ORDER BY updated_at
      """,
      limit=SYNC_CONNECTION_BATCH,
    )
  summary = {"polled": 0, "changed": 0, "failed": 0, "pollNotReached": 0}
  for index, row in enumerate(due):
    if run.poll_out_of_time():
      summary["pollNotReached"] = len(due) - index
      break
    summary["polled"] += 1
    try:
      after = await _in_company(row["company_id"], partial(_refresh_connection, run, row))
      if (after["state"], after["sub_status"]) != (row["state"], row["sub_status"]):
        summary["changed"] += 1
    except Exception as error:
      summary["failed"] += 1
      message = failure_text(error)
      run.failures.append(_RunFailure("connection poll", message, row=True))
      log.warning("collections connection poll failed", connectionId=row["id"], companyId=row["company_id"], error=message)
  return summary


async def _refresh_connection(run: _Run, row: Row, session: AsyncSession) -> Row:
  deps = ConnectionServiceDeps(session=session, company_id=row["company_id"], actor=None, env=run.env, now=run.now, adapter_for=run.adapter_for)
  return await refresh_row(deps, row)


async def _reconcile_forward_rows() -> dict[str, int]:
  async with _session() as session:
    counts = await reconcile_collection_forwards(session)
  return {
    "createdPayments": counts["created_payments"],
    "createdCredits": counts["created_credits"],
    "reverted": counts["reverted"],
    "skipped": counts["skipped"],
  }


def _forwards_wire(summary: ForwardDrainSummary) -> dict[str, int]:
  counts = asdict(summary)
  return {**{key: value for key, value in counts.items() if key != "lease_lost"}, "leaseLost": counts["lease_lost"]}


async def _drain_forwards(run: _Run) -> dict[str, int]:
  async with _session() as session:
    deps = ForwardDrainDeps(
      session=session,
      now=run.current,
      adapter_for=run.adapter_for,
      log=log,
      clock=run.clock,
      budget_ms=min(FORWARD_SYNC_BUDGET_MS, run.budget_ms),
    )
    return _forwards_wire(await drain_collection_forwards(deps))


async def _sweep_upkeep(run: _Run) -> dict[str, int]:
  async with _session() as session:
    return await sweep_upkeep(run.sweep_deps(session))


async def _nightly_sweep(run: _Run) -> tuple[dict[str, int], bool]:
  """The full sweep, and whether it ended inside its half of the time left before the settlement work."""
  started, budget_ms = run.clock(), run.before_settlements() // 2
  async with _session() as session:
    summary = await sweep_collection_payments(run.sweep_deps(session, budget_ms))
  return summary, run.clock() - started <= budget_ms


async def _reconcile(run: _Run, *, only_mismatched: bool) -> dict[str, Any]:
  async with _session() as session:
    deps = ReconcileDeps(session=session, now=run.current, adapter_for=run.adapter_for, log=log, clock=run.clock, budget_ms=run.before_settlements())
    return await reconcile_cases(deps, only="mismatched" if only_mismatched else "all")


# ── The cases ────────────────────────────────────────────────────────────────────────────────────────────────


class _CaseSync:
  """Steps 2 to 5: every case is retried or read at most once a run, and no call starts that could end after the budget."""

  def __init__(self, run: _Run, *, budget_ms: float) -> None:
    self.run = run
    self.budget_ms = budget_ms
    self.started = run.clock()
    self.summary = dict.fromkeys(("released", "retried", "registered", "changes", "refreshed", "failed"), 0)
    self.handled: set[str] = set()

  async def run_all(self) -> dict[str, int]:
    steps: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
      ("reservation release", self._release_reservations),
      ("submission lookup", self._retry_submissions),
      ("change feed", self._follow_change_feed),
      ("safety net", self._safety_net),
    )
    for part, step in steps:
      try:
        await step()
      except Exception as error:
        self._fail(part, None, error)
    return self.summary

  def _has_time_for(self, need_ms: float) -> bool:
    """Whether a call that may take `need_ms` still ends inside the budget."""
    return self.run.clock() - self.started + need_ms <= self.budget_ms

  def _fail(self, scope: str, case_id: str | None, error: Exception) -> None:
    self.summary["failed"] += 1
    message = str(error.code) if isinstance(error, CollectionsError) else failure_text(error)
    # Without a case id the lookup or the feed itself failed: a part of the run.
    self.run.failures.append(_RunFailure(scope, message, row=case_id is not None))
    log.warning(f"collections {scope} failed", caseId=case_id, error=message)

  async def _release_reservations(self) -> None:
    async with _session() as session:
      released = await read_rows(
        session,
        "DELETE FROM collection_cases WHERE submission_status = 'preparing' AND updated_at < CAST(CAST(:before AS text) AS timestamptz) RETURNING id",
        before=self.run.ago(STALE_PREPARING_MS),
      )
    self.summary["released"] = len(released)

  async def _retry_submissions(self) -> None:
    async with _session() as session:
      submitted = await read_rows(
        session,
        """
        SELECT id, company_id, updated_at, submission_attempts FROM collection_cases
         WHERE submission_status = 'submitted' AND updated_at < CAST(CAST(:before AS text) AS timestamptz) ORDER BY updated_at LIMIT :limit
        """,
        before=self.run.ago(SUBMITTED_RETRY_AFTER_MS),
        limit=SYNC_CASE_BATCH,
      )
    now = self.run.current()
    for row in submitted:
      rest = timedelta(milliseconds=submission_retry_delay_ms(row["submission_attempts"] or 0))
      if datetime.fromisoformat(row["updated_at"]) + rest > now:
        continue
      if not self._has_time_for(COLLECTIONS_LONG_TIMEOUT_MS):
        break
      self.handled.add(row["id"])
      try:
        await self._retry(row)
      except Exception as error:
        self._fail("submission retry", row["id"], error)

  async def _retry(self, row: Row) -> None:
    run = self.run
    result = await _in_company(
      row["company_id"], lambda session: retry_submitted_case(session, row["id"], now=run.current(), adapter_for=run.adapter_for, log=log)
    )
    self.summary["retried"] += 1
    if result is not None and result.registered:
      self.summary["registered"] += 1

  async def _refresh(self, row: Row) -> None:
    if row["id"] in self.handled:
      return
    submitted = row["submission_status"] == "submitted"
    if not self._has_time_for(COLLECTIONS_LONG_TIMEOUT_MS if submitted else COLLECTIONS_DEFAULT_TIMEOUT_MS):
      return
    self.handled.add(row["id"])
    run = self.run

    async def read(session: AsyncSession) -> Row:
      return await refresh_case(session, row, now=run.current(), adapter_for=run.adapter_for, log=log)

    try:
      if submitted:
        await self._retry(row)
        return
      after = await _in_company(row["company_id"], read)
      self.summary["failed" if after["sync_error"] and after["sync_error"] != row["sync_error"] else "refreshed"] += 1
    except Exception as error:
      self._fail("case refresh", row["id"], error)

  async def _follow_change_feed(self) -> None:
    for row in await self._cases_from_change_feed():
      await self._refresh(row)

  async def _cases_from_change_feed(self) -> list[Row]:
    """Read the change feed after the stored cursor (with an overlap) and answer the cases it names."""
    adapter = _connect_adapter() if self.run.feed_adapter is ... else self.run.feed_adapter
    if adapter is None:
      return []
    async with _session() as session:
      # Until a company has connected through Connect (any state: a disconnected one may still close cases) there is nothing to read, and a
      # dark installation never calls Connect from this cron.
      if await read_row(session, "SELECT id FROM collection_connections WHERE route = 'connect' LIMIT 1") is None:
        return []
      cursor = (await _read_state(session)).get("cursor")

    after, highest = change_feed_start(cursor), _position(cursor)
    # A case change names our own case id and the company it belongs to.
    case_companies: dict[str, str] = {}
    for _ in range(CHANGES_MAX_PAGES):
      page = await adapter.changes({"after": after, "limit": CHANGES_PAGE})
      for change in page["changes"]:
        self.summary["changes"] += 1
        highest = max(int(change["seq"]), -1 if highest is None else highest)
        if change["kind"] == "case":
          case_companies[change["ref"]] = change["companyRef"]
      if not page["next"] or not page["changes"]:
        break
      after = page["next"]

    async with _session() as session:
      if highest is not None and str(highest) != cursor:
        await update_rows(session, CollectionSyncState, {"cursor": str(highest)}, _STATE.c.id == 1)
      rows = await read_rows(
        session,
        """
        SELECT * FROM collection_cases
         WHERE id::text = ANY(CAST(:ids AS text[])) AND is_open AND submission_status IN ('submitted', 'registered') ORDER BY created_at, id
        """,
        ids=list(case_companies),
      )
    return [row for row in rows if _same_company(row, case_companies)]

  async def _safety_net(self) -> None:
    for row in await self._due_for_safety_net():
      await self._refresh(row)

  async def _due_for_safety_net(self) -> list[Row]:
    """Open registered cases due for a re-read, never read first, then the longest unread: fake ones every few minutes, the rest once a
    day."""
    async with _session() as session:
      return await read_rows(
        session,
        """
        SELECT c.*
          FROM (SELECT * FROM collection_cases
                 WHERE is_open AND submission_status = 'registered'
                   AND (last_synced_at IS NULL OR last_synced_at < CAST(CAST(:fake_before AS text) AS timestamptz))
                 ORDER BY last_synced_at NULLS FIRST LIMIT :limit) c
          LEFT JOIN collection_connections n ON n.id = c.connection_id
         WHERE n.route = 'fake' OR c.last_synced_at IS NULL OR c.last_synced_at < CAST(CAST(:before AS text) AS timestamptz)
         ORDER BY c.last_synced_at NULLS FIRST LIMIT :batch
        """,
        fake_before=self.run.ago(FAKE_CASE_REFRESH_MS),
        before=self.run.ago(CASE_SAFETY_NET_MS),
        limit=SYNC_CASE_BATCH * 2,
        batch=SYNC_CASE_BATCH,
      )


def _same_company(row: Row, case_companies: Mapping[str, str]) -> bool:
  """A change for a case of another company is a fault upstream: never act on it."""
  same = case_companies[row["id"]] == row["company_id"]
  if not same:
    log.warning("collections change names another company; ignored", caseId=row["id"])
  return same


def _connect_adapter() -> CollectionsAdapter | None:
  """The installation's Connect adapter, when it has a connector key: the only adapter with a feed."""
  ensure_collections_adapters()
  return get_registered_collections_adapter("connect")
