"""The reports' background jobs. reports.ledger_account_days_build (*/10 * * * *, port of
src/app/api/reports/ledger-account-days/build/cron) keeps the ledger summaries and the tag set summary complete and compact.

It builds the companies that existed before the summaries: until a company is built its reports read the lines, so this only
makes them fast, never right. Smallest first, one company per transaction. Then it folds the slot rows writers left (each
connection adds to its own row, so postings never queue on each other) into one row per key.

No CRON_SECRET and no maxDuration: a run is an actor, its JSON summary the return value. Cross-company by design."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.common.run_budget import RunBudget, run_budget
from api.logging import Logger
from api.reports import ledger_account_days, ledger_tagset_days
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor

# No new work after this long: one more build may run its 30 s, and the job is meant to end within a minute.
TIME_BUDGET_MS = 25_000
# Companies read per pass; the loop asks again until the budget is spent.
BATCH = 200
# Above this many verifikat a build takes over a second and the company's postings wait for it: built at night only.
LARGE_COMPANY_ENTRIES = 20_000
NIGHT_END_HOUR = 5
_STOCKHOLM = ZoneInfo("Europe/Stockholm")

# The company's lock wait gave up after its 2 s lock_timeout.
_LOCK_NOT_AVAILABLE = "55P03"

type CompanyWork = Callable[[AsyncSession, UUID], Awaitable[object]]


def _now() -> datetime:
  return datetime.now(UTC)


def _now_ms() -> float:
  return int(_now().timestamp() * 1000)


@dataclass(slots=True)
class _Run:
  log: Logger
  budget: RunBudget
  failed: set[UUID] = field(default_factory=set)
  skipped: int = 0

  @property
  def limit(self) -> int:
    """A failed company is listed again: it takes no place of the others."""
    return BATCH + len(self.failed)

  async def work(self, work: CompanyWork, company_id: UUID, *, table: str, step: str) -> bool:
    """One company in a transaction of its own; False when it failed, and it is not tried again in the run.

    A lock wait that gave up (the company is busy with an import) is the one failure the next run fixes by itself: a warning.
    Any other comes back the same way every ten minutes, so it is an error a person must look at (accounted#115)."""
    try:
      async with AsyncSessionMaker() as session:
        await work(session, company_id)
    except SQLAlchemyError as error:
      self.failed.add(company_id)
      self.skipped += 1
      code = pg_error_code(error) if isinstance(error, DBAPIError) else None
      if code == _LOCK_NOT_AVAILABLE:
        self.log.warning(f"{table} {step} skipped", companyId=str(company_id), code=code)
      else:
        reason = pg_error_message(error) if isinstance(error, DBAPIError) else str(error)
        self.log.error(f"{table} {step} failed", companyId=str(company_id), code=code, reason=reason)  # noqa: TRY400 - as the TS log.error
      return False
    return True

  async def drain(self, listing: Callable[[AsyncSession, int], Awaitable[list[UUID]]], work: CompanyWork, *, table: str, step: str) -> int:
    """Works through every listed company until none is left or the budget is spent; returns how many it did."""
    done = 0
    while self.budget.allows():
      async with AsyncSessionMaker() as session:
        listed = await listing(session, self.limit)
      companies = [company_id for company_id in listed if company_id not in self.failed]
      if not companies:
        break
      for company_id in companies:
        if not self.budget.allows():
          break
        done += await self.work(work, company_id, table=table, step=step)
    return done


async def _build_pending(run: _Run) -> tuple[int, int]:
  """(built, deferred): the companies without summaries, smallest first; a large one waits for the night."""
  night = _now().astimezone(_STOCKHOLM).hour < NIGHT_END_HOUR
  built = 0
  while run.budget.allows():
    async with AsyncSessionMaker() as session:
      listed = await ledger_account_days.ledger_account_days_pending(session, run.limit)
    pending = [(company_id, entries) for company_id, entries in listed if company_id not in run.failed]
    if not pending:
      break
    for at, (company_id, entries) in enumerate(pending):
      if not run.budget.allows():
        break
      if not night and entries > LARGE_COMPANY_ENTRIES:
        # Every company after this one is large too.
        return built, len(pending) - at
      built += await run.work(ledger_account_days.build_ledger_account_days, company_id, table="ledger_account_days", step="build")
  return built, 0


@with_cron_context("cron.ledger_account_days_build")
async def run_ledger_account_days_build(ctx: CronContext) -> dict[str, Any]:
  started = _now_ms()
  # RunBudget.allows is inclusive, the TS's test was not: the last millisecond is no longer the budget's.
  run = _Run(ctx.log, run_budget(started, TIME_BUDGET_MS - 1, now=_now_ms))
  with db_context(DBContext(actor_type="cron", actor_label="cron.ledger_account_days_build")):
    built, deferred = await _build_pending(run)
    account_days, tagset_days = ledger_account_days, ledger_tagset_days
    compacted = await run.drain(
      account_days.ledger_account_days_unfolded, account_days.compact_ledger_account_days, table="ledger_account_days", step="compaction"
    )
    # A company without tags is instant, so the tag sets have no night rule.
    tagsets_built = await run.drain(tagset_days.ledger_tagset_days_pending, tagset_days.build_ledger_tagset_days, table="ledger_tagset_days", step="build")
    tagsets_compacted = await run.drain(
      tagset_days.ledger_tagset_days_unfolded, tagset_days.compact_ledger_tagset_days, table="ledger_tagset_days", step="compaction"
    )
  counts = {"built": built, "compacted": compacted, "skipped": run.skipped, "deferred": deferred}
  ctx.log.info("ledger_account_days build run", **counts, tagsetsBuilt=tagsets_built, tagsetsCompacted=tagsets_compacted, durationMs=round(_now_ms() - started))
  return {**counts, "tagsets_built": tagsets_built, "tagsets_compacted": tagsets_compacted}


@actor(
  actor_name="reports.ledger_account_days_build",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("*/10 * * * *", timezone=UTC),
  max_retries=0,
)
async def reports_ledger_account_days_build() -> None:
  await run_ledger_account_days_build()
