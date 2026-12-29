"""The server's half of the underlag run (crm#1581; port of
src/extensions/general/arcim-migration/lib/document-import-continuation.ts).

The run is a chain of time-budgeted slices (import_documents) that used to move only while a browser tab asked for the
next one. The summary keeps the cursor a run stopped at (document_import_run); this worker, run every minute by its cron,
carries such a run on from that cursor. A slice here sweeps until the run's deadline, not for the tab's 30 s: every slice
first pays the provider's whole listing, about two minutes for 17 000 Fortnox files.

One driver at a time. The worker takes a run the tab left silent, or one it drove itself, and the import route refuses a
tab while the server drives (document_import_driven_by_server). Two workers claim a run by compare-and-set on the row's
updated_at, which every write moves (its trigger stamps the transaction's now()), so the loser sees zero rows and moves
on. A tab that wakes up mid-claim is the one race left: its upsert drops the worker's lease, the worker's next
compare-and-set finds nothing and stops. Neither duplicates a file: the import's deterministic document id makes two
drivers converge on one row.

The worker acts as the member whose tab drove the run's latest slice (the row's user_id, kept by every write here), and
stops once they can no longer write in the company.

Each write was a request of its own in Accounted. Here each is committed as it lands, so a claim is seen by the other
workers at once and no transaction is held open while a provider is asked."""

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.common.execution_budget import ExecutionBudgetExceeded, with_execution_deadline
from api.common.js_json import js_stringify, utf16_sort_key
from api.common.logger import create_logger
from api.migration_providers import import_documents as sweep
from api.migration_providers.document_import_run import (
  DOCUMENT_IMPORT_RUN_KEY,
  DOCUMENT_IMPORT_SERVER_MAX_FAILURES,
  DOCUMENT_IMPORT_SERVER_WINDOW_MS,
  Summary,
  document_import_run_facts,
  document_import_run_still_current,
  document_import_server_may_claim,
  fold_document_import_slice,
  mark_document_import_needs_reconnect,
  parse_document_import_run,
  without_server_hold,
)
from api.migration_providers.import_documents import FortnoxDocumentScopesRequiredError, provider_reconnect_code
from api.migration_providers.provider_errors import ProviderCallError

log = create_logger("extensions/arcim-migration/document-import-continuation")

_EXTENSION_ID: Final = "arcim-migration"
_WRITE_ROLES: Final = frozenset({"owner", "admin", "member"})
"""The roles that may run the import themselves (the route refuses viewers)."""

DOCUMENT_IMPORT_LEASE_MS: Final = 15 * 60_000
"""Longer than the cron's time limit (800 s), so a worker that is ended lets go of its run on its own."""
_MIN_SLICE_START_MS: Final = 4 * 60_000
"""A slice starts only with this much sweep left before the deadline: it pays the provider's whole listing first."""
_RETRY_BACKOFF_MS: Final = tuple(minutes * 60_000 for minutes in (5, 10, 20, 40))
"""Waits after the 1st, 2nd, 3rd and 4th failed attempt in a row; the 5th stops the server's tries."""
_FRESHNESS_CHECK_MS: Final = 60_000
_CANDIDATE_LIMIT: Final = 50
_STILL_TRYING: Final = [str(n) for n in range(DOCUMENT_IMPORT_SERVER_MAX_FAILURES)]
"""The failure counts the server still tries again at, as stored text."""

type ImportDocuments = Callable[..., Awaitable[dict[str, Any]]]


def _now_ms() -> float:
  return time.time() * 1000


def _iso(ms: float) -> str:
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class _Driver:
  """Who the worker acts as and which connection it reads."""

  user_id: str
  consent_id: str


type _NoDriver = Literal["company_archived", "driver_not_a_writer", "connection_unknown", "run_outdated"]


def _empty_outcome() -> dict[str, int]:
  """eligible: unfinished runs the server could take now. reconnect: refused by the provider, waiting for a reconnect.
  failed: attempts to be tried again. interrupted: attempts ended mid-slice, counted from the lease they left behind.
  released: runs let go of for good (outdated, no connection, no writer)."""
  return dict.fromkeys(("eligible", "claimed", "slices", "completed", "reconnect", "failed", "interrupted", "released"), 0)


async def run_document_import_continuation(
  session: AsyncSession,
  *,
  deadline: float,
  hard_deadline: float | None = None,
  now: Callable[[], float] = _now_ms,
  import_documents: ImportDocuments | None = None,
  worker_id: str | None = None,
) -> dict[str, int]:
  """Carry on every unfinished underlag run the server may take. No file is started after `deadline` (epoch ms), and no
  slice with less than _MIN_SLICE_START_MS left before it; `hard_deadline` bounds a slice that overruns."""
  worker = _Worker(
    session,
    deadline=deadline,
    hard_deadline=deadline + 60_000 if hard_deadline is None else hard_deadline,
    now=now,
    import_documents=import_documents or sweep.import_provider_documents,
    id=worker_id or str(uuid4()),
  )
  for row in await worker.candidates():
    if deadline - now() < _MIN_SLICE_START_MS:
      break
    run = parse_document_import_run(row["value"])
    if run is None or not document_import_server_may_claim(run, now()):
      continue
    worker.outcome["eligible"] += 1
    try:
      await worker.continue_run(row, run)
    except Exception as error:
      # A read or write the database refused: this run waits for the next cron run, the others still get theirs.
      await session.rollback()
      log.error("underlag run could not be continued on the server", error, {"companyId": row["company_id"]})  # noqa: TRY400 (the TS log line)
  return worker.outcome


@dataclass(slots=True)
class _Worker:
  session: AsyncSession
  deadline: float
  hard_deadline: float
  now: Callable[[], float]
  import_documents: ImportDocuments
  id: str
  outcome: dict[str, int] = field(default_factory=_empty_outcome)

  async def candidates(self) -> list[dict[str, Any]]:
    """Unfinished runs written to within the window, oldest first; the row's updated_at is never older than the summary's
    own, so this only narrows. Runs waiting for a reconnect or given up on are left out here, not after the limit: fifty
    of them would otherwise crowd out every run the server could take."""
    result = await self.session.execute(
      text(
        """SELECT id::text, company_id::text, user_id::text, value, updated_at::text FROM extension_data
        WHERE extension_id = :e AND key = :k AND value->>'complete' = 'false'
          AND (value->>'needsReconnect' IS NULL OR value->>'needsReconnect' = 'false')
          AND (value->>'serverFailures' IS NULL OR value->>'serverFailures' = ANY(CAST(:trying AS text[])))
          AND updated_at >= :since
        ORDER BY extension_data.updated_at LIMIT :n"""
      ),
      {
        "e": _EXTENSION_ID,
        "k": DOCUMENT_IMPORT_RUN_KEY,
        "trying": _STILL_TRYING,
        "since": datetime.fromtimestamp((self.now() - DOCUMENT_IMPORT_SERVER_WINDOW_MS) / 1000, UTC),
        "n": _CANDIDATE_LIMIT,
      },
    )
    rows = [dict(row) for row in result.mappings()]
    await self.session.commit()
    return rows

  async def compare_and_set(self, row_id: str, version: str, value: Summary) -> str | None:
    """Write the summary only if the row is still the version read. The new version, or None when someone else wrote
    first."""
    written = await self.session.execute(
      text(
        """UPDATE extension_data SET value = CAST(:v AS jsonb)
        WHERE id = CAST(:id AS uuid) AND updated_at = CAST(CAST(:version AS text) AS timestamptz)
        RETURNING updated_at::text"""
      ),
      {"id": row_id, "version": version, "v": js_stringify(value)},
    )
    new_version: str | None = written.scalar_one_or_none()
    await self.session.commit()
    return new_version

  async def driver(self, row: dict[str, Any], run: Summary) -> _Driver | _NoDriver:
    """Who the worker acts as and which connection it reads, or why it may not continue."""
    ids = {"c": row["company_id"], "u": row["user_id"]}

    async def rows(sql: str) -> list[dict[str, Any]]:
      return [pg_row(found) for found in (await self.session.execute(text(sql), ids)).mappings()]

    company = await rows("SELECT archived_at FROM companies WHERE id = CAST(:c AS uuid)")
    member = await rows("SELECT role::text AS role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)")
    accepted = await rows('SELECT id, provider, created_at AS "createdAt" FROM provider_consents WHERE company_id = CAST(:c AS uuid) AND status = 1')
    ledger = await rows(
      f"SELECT imported_at, created_at FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL} ORDER BY created_at DESC LIMIT 1"
    )
    await self.session.commit()

    if not company or company[0]["archived_at"]:
      return "company_archived"
    if not member or member[0]["role"] not in _WRITE_ROLES:
      return "driver_not_a_writer"
    facts = document_import_run_facts(run, accepted, ledger[0] if ledger else None)
    if facts["connection"] is None:
      return "connection_unknown"
    if not document_import_run_still_current(run, facts):
      return "run_outdated"
    return _Driver(user_id=row["user_id"], consent_id=facts["connection"]["id"])

  async def give_up(self, row_id: str, version: str, run: Summary) -> bool:
    """Let go of the run for good: the server stops trying, and the run is the tab's again."""
    released = await self.compare_and_set(row_id, version, {**without_server_hold(run), "serverFailures": DOCUMENT_IMPORT_SERVER_MAX_FAILURES})
    self.outcome["released"] += released is not None
    return released is not None

  async def continue_run(self, row: dict[str, Any], run: Summary) -> None:
    company_id = row["company_id"]
    driver = await self.driver(row, run)
    if not isinstance(driver, _Driver):
      # For good: none of these heals by waiting. Whoever starts the run again (and so becomes its driver) gives the
      # server a new one.
      log.info("underlag run not continued on the server", {"companyId": company_id, "reason": driver})
      await self.give_up(row["id"], row["updated_at"], run)
      return

    # A lease still on the summary (lapsed, or the run would not be claimable) was never let go, so the worker that took
    # it was ended in the middle of a slice. A slice writes its cursor only when it ends, so that attempt left nothing
    # else behind: it is counted here as a failed attempt, by the claim that finds it. A folded slice starts the count
    # over, so only attempts in a row that folded nothing reach the cap.
    interrupted = "lease" in run
    failures = run.get("serverFailures", 0) + interrupted
    self.outcome["interrupted"] += interrupted
    if interrupted and failures >= DOCUMENT_IMPORT_SERVER_MAX_FAILURES:
      # The page shows the run as stopped and offers to carry on from the cursor. Reported once, here, because the
      # attempts that were ended could not report themselves.
      if await self.give_up(row["id"], row["updated_at"], run):
        log.error(
          "underlag run stopped on the server: its attempts kept being ended mid-slice",
          {"companyId": company_id, "failures": failures, "cursor": run["nextCursor"], **{key: run[key] for key in ("provider", "scanned", "total")}},
        )
      return

    held = {**run, "lease": self.lease(), **({"serverFailures": failures} if interrupted else {})}
    version = await self.compare_and_set(row["id"], row["updated_at"], held)
    if version is None:
      return
    self.outcome["claimed"] += 1
    log.info(
      "underlag run continued on the server",
      {
        "companyId": company_id,
        **{key: run[key] for key in ("provider", "scanned", "total")},
        **({"interruptedAttempts": failures} if interrupted else {}),
      },
    )
    await _Attempt(self, row, driver, held, version).run()

  def lease(self) -> dict[str, str]:
    return {"owner": self.id, "until": _iso(self.now() + DOCUMENT_IMPORT_LEASE_MS)}


class _Attempt:
  """One claimed run, slice by slice, until it is finished, lost or out of time."""

  def __init__(self, worker: _Worker, row: dict[str, Any], driver: _Driver, held: Summary, version: str) -> None:
    self.worker, self.row, self.driver = worker, row, driver
    self.current, self.version = held, version
    self.holding = True
    self.context_stale = False
    self.context_checked_at = worker.now()
    self.folded = False
    """This claim stored at least one slice: the run moved."""

  async def run(self) -> None:
    worker = self.worker
    try:
      while self.holding and worker.deadline - worker.now() >= _MIN_SLICE_START_MS:
        if not await self._slice():
          break
    except Exception as error:
      await worker.session.rollback()
      await self._ended_by(error)
    # Not in a `finally`: a worker ended from outside (its time limit, a shutdown) keeps its lease, as one the platform
    # killed did, and the next claim counts the attempt.
    if self.holding:
      await self._let_go()

  async def _should_continue(self) -> bool:
    """Asked between files: once a minute, whether the run is still this worker's and still may be continued."""
    worker = self.worker
    if worker.now() - self.context_checked_at < _FRESHNESS_CHECK_MS:
      return True
    self.context_checked_at = worker.now()
    found = await worker.session.execute(text("SELECT updated_at::text FROM extension_data WHERE id = CAST(:id AS uuid)"), {"id": self.row["id"]})
    if found.scalar_one_or_none() != self.version:
      self.context_stale = True
      return False
    refreshed = await worker.driver(self.row, self.current)
    if not isinstance(refreshed, _Driver) or refreshed.consent_id != self.driver.consent_id:
      self.context_stale = True
      return False
    return True

  async def _slice(self) -> bool:
    """One slice, stored; whether to go on with the next."""
    worker, cursor = self.worker, self.current["nextCursor"]
    result = await with_execution_deadline(
      worker.hard_deadline,
      "underlag-continuation",
      lambda: worker.import_documents(
        worker.session,
        company_id=self.row["company_id"],
        user_id=self.driver.user_id,
        consent_id=self.driver.consent_id,
        cursor=cursor,
        # The sweep runs to the deadline, not for a fixed budget.
        time_budget_ms=worker.deadline - worker.now(),
        sweep_deadline=worker.deadline,
        should_continue=self._should_continue,
      ),
    )
    if self.context_stale:
      return False
    worker.outcome["slices"] += 1
    # The sweep always moves past at least one file; a slice that says it stopped short without moving would have the
    # server spin on it.
    reached = result["nextCursor"]
    if result["partial"] and (not reached or (cursor is not None and utf16_sort_key(reached) <= utf16_sort_key(cursor))):
      raise RuntimeError("UNDERLAG_RUN_NOT_ADVANCING")
    summary = fold_document_import_slice(
      self.current, result, cursor, _iso(worker.now()), {"driver": "server", "consentId": self.driver.consent_id, "run": self.current["startedAt"]}
    )
    # `current` is the version this worker holds, so its next slice always continues it; None would mean the run is not
    # this one.
    if summary is None:
      return False
    following = summary if summary["complete"] else {**summary, "lease": worker.lease()}
    written = await worker.compare_and_set(self.row["id"], self.version, following)
    if written is None:
      # A tab wrote in between: it drives the run now.
      self.holding = False
      return False
    self.version, self.current, self.folded = written, following, True
    if following["complete"]:
      self.holding = False
      worker.outcome["completed"] += 1
      counted = ("total", "linked", "skipped", "unmatched", "failed", "locked")
      log.info("underlag run finished on the server", {"companyId": self.row["company_id"], **{key: following[key] for key in counted}})
    return self.holding

  async def _ended_by(self, error: Exception) -> None:
    worker, current = self.worker, self.current
    company_id, row_id = self.row["company_id"], self.row["id"]
    if isinstance(error, ExecutionBudgetExceeded) and self.folded:
      # Out of time after a slice was stored is a deferral: the next cron run takes it on from the new cursor. Out of time
      # with nothing stored is a failed attempt: a slice that never ends would otherwise repeat, uncounted, for fourteen
      # days.
      log.info("underlag run deferred to the next server run", {"companyId": company_id})
      return
    self.holding = False
    if isinstance(error, ProviderCallError) and error.code == "PROVIDER_LICENSE_MISSING":
      await worker.give_up(row_id, self.version, current)
      log.info("underlag run on the server stopped: the Fortnox license is missing", {"companyId": company_id})
    elif provider_reconnect_code(error):
      marked = mark_document_import_needs_reconnect(current, current["provider"], current["nextCursor"], _iso(worker.now()))
      if marked and await worker.compare_and_set(row_id, self.version, marked):
        worker.outcome["reconnect"] += 1
      refusal = error.refusal if isinstance(error, FortnoxDocumentScopesRequiredError) else {}
      log.warn("underlag run on the server stopped: the provider refused the connection", {"companyId": company_id, "provider": current["provider"], **refusal})
    else:
      failures = current.get("serverFailures", 0) + 1
      retry_in = _RETRY_BACKOFF_MS[int(min(failures, len(_RETRY_BACKOFF_MS))) - 1]
      worker.outcome["failed"] += 1
      log.error("underlag run on the server failed", error, {"companyId": company_id, "failures": failures, "cursor": current["nextCursor"]})
      retry = {"serverFailures": failures, "serverRetryAt": _iso(worker.now() + retry_in)}
      await worker.compare_and_set(row_id, self.version, {**without_server_hold(current), **retry})

  async def _let_go(self) -> None:
    """Drop the lease, so the next cron run takes the run at once and not after it."""
    released = {key: value for key, value in self.current.items() if key != "lease"}
    try:
      await self.worker.compare_and_set(self.row["id"], self.version, released)
    except Exception as error:
      await self.worker.session.rollback()
      log.warn("underlag run lease not released", {"companyId": self.row["company_id"], "reason": str(error)})
