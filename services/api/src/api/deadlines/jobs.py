"""The deadline jobs (PLAN 4.5): the daily statuses (replaces GET /api/deadlines/status/cron) and the nightly repair of
the generated tax deadlines (replaces GET /api/tax-deadlines/cron)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.cron_context import CronContext, with_cron_context
from api.common.dates import today_iso_stockholm
from api.common.db import DBContext, set_session_context
from api.deadlines.status_engine import DeadlineStatusUpdate, update_deadline_statuses
from api.tax import deadline_generator
from api.tax.deadline_generator import BackfillPass, EuTradePass, NewYearPass
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

# No company is started this long into the run. A rolling 183-day horizon flags every company with a recurring obligation
# on the same night, and 2 January regenerates all of them; the pass stops here rather than running into the next job.
RUN_BUDGET_MS = 240_000


@asynccontextmanager
async def _open_session(company_id: str | None) -> AsyncIterator[AsyncSession]:
  """deadline_generator.SessionOpener."""
  async with AsyncSessionMaker() as session:
    await set_session_context(session, DBContext(company_id=UUID(company_id) if company_id else None, actor_type="cron"))
    yield session
    await session.commit()


@with_cron_context("cron.deadlines_status")
async def refresh_deadline_statuses(ctx: CronContext) -> DeadlineStatusUpdate:
  async with AsyncSessionMaker() as session:
    try:
      result = await update_deadline_statuses(session)
    finally:
      # One update failing fails the run, but the other one stands.
      await session.commit()
  ctx.log.info("deadline status cron summary", updated=result.updated, newlyOverdue=result.newly_overdue, newlyActionNeeded=result.newly_action_needed)
  return result


@actor(actor_name="deadlines.status", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("0 6 * * *"))
async def deadlines_status() -> None:
  await refresh_deadline_statuses()


@with_cron_context("cron.tax_deadlines")
async def repair_tax_deadlines(ctx: CronContext) -> dict[str, int | bool]:
  """Daily recovery plus the annual horizon extension.

  Both passes stop starting companies at the time budget. A company not reached keeps missing its rows, so the next run
  finds and repairs it; how many were left is logged as an error, so a run that keeps falling behind is seen."""
  is_annual_run = today_iso_stockholm()[5:] == "01-02"
  deadline = ctx.started_at + RUN_BUDGET_MS

  # Each step logs its own failure before raising so a partial failure names the failed step in the audit trail instead of
  # surfacing as an anonymous cron error.
  annual = NewYearPass()
  if is_annual_run:
    try:
      annual = await deadline_generator.generate_new_year_deadlines(_open_session, deadline=deadline)
    except Exception:
      ctx.log.exception("new-year deadline generation failed")
      raise

  recovery: BackfillPass
  try:
    recovery = await deadline_generator.backfill_missing_tax_deadlines(_open_session, deadline=deadline)
  except Exception:
    ctx.log.exception("tax deadline backfill failed")
    raise

  # Helårsmoms periods whose books now show EU trade with the setting off: recorded, and their rows moved to the earlier
  # date. Missing rows come first: this pass only moves dates. It has what is left of the run budget, not a minute of it: a
  # minute read about a third of the companies queued each night, so a company's books were read every third night and EU
  # trade booked close to the earlier date could be read after it (crm#2167). It takes the companies read longest ago
  # first, so a night that runs short is caught up by the next.
  eu_trade = EuTradePass()
  try:
    eu_trade = await deadline_generator.align_yearly_vat_deadlines_with_books(_open_session, deadline=deadline)
  except Exception:
    # The repair above has committed; a pass that only moves dates earlier must not turn the run into a failure or hide its
    # summary.
    ctx.log.exception("helårsmoms EU-trade pass failed")

  # The repair pass is what the next run resumes from: a company the new-year pass did not reach is one of the companies
  # the repair finds.
  if recovery.companies_not_reached > 0 or annual.companies_not_reached > 0:
    ctx.log.error(
      "tax deadline generation stopped at its time budget; the companies left are repaired by the next run",
      error="tax deadline run out of time",
      companiesNotReached=recovery.companies_not_reached,
      newYearCompaniesNotReached=annual.companies_not_reached,
      companiesRepaired=recovery.companies_repaired,
      companiesScanned=recovery.companies_scanned,
    )

  summary: dict[str, int | bool] = {
    "isAnnualRun": is_annual_run,
    "usersProcessed": annual.users_processed,
    "companiesScanned": recovery.companies_scanned,
    "companiesRepaired": recovery.companies_repaired,
    "companiesNotReached": recovery.companies_not_reached,
    "totalCreated": annual.total_created + recovery.total_created,
    "euTradeCompaniesChecked": eu_trade.companies_checked,
    "euTradeCompaniesMoved": eu_trade.companies_moved,
    "euTradeCompaniesNotReached": eu_trade.companies_not_reached,
  }
  ctx.log.info("tax deadlines cron summary", **summary)
  return summary


@actor(actor_name="deadlines.tax_deadlines", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("0 0 * * *"))
async def deadlines_tax_deadlines() -> None:
  await repair_tax_deadlines()
