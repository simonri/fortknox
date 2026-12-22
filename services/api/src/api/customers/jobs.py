"""The personnummer repair as a worker job (replaces GET /api/customers/personal-number-repair/cron, PLAN 4.5).

Accounted scheduled the route on Docker only, for a self-hosted database that upgrades with a personnummer in
customers.org_number; its hosted schedule leaves it out, because where the check customers_individual_no_org_number is
validated no such row can exist. Every Fortknox database is created with the check validated, so the actor has no cron
trigger here either: it is what an operator enqueues (or `api.cli parties
repair-customer-personal-number-in-org-number`) should rows from elsewhere ever need it.
"""

from datetime import UTC, datetime
from typing import Any

from api.common.cron_context import CronContext, with_cron_context
from api.customers.org_number_repair import OrgNumberRepairRun, repair_individual_org_numbers
from api.worker import AsyncSessionMaker, TaskPriority, actor

TIME_LIMIT_MS = 300_000
# No row is written after this; one write and its audit row finish well inside the rest, and the next run carries on
# where this one stopped.
RUN_BUDGET_MS = 200_000

# The run that reports rows it could not write as an error: the one that starts in the first five minutes after 06:00
# UTC. On its five-minute schedule that is one run a day; the others say it as a warning, so a row that keeps failing
# reaches the error tracker once a day, not 288 times.
REPORT_HOUR_UTC = 6
RUN_INTERVAL_MINUTES = 5


def _is_daily_report_run(started_at: int) -> bool:
  at = datetime.fromtimestamp(started_at / 1000, UTC)
  return at.hour == REPORT_HOUR_UTC and at.minute < RUN_INTERVAL_MINUTES


@with_cron_context("cron.customer_personal_number_repair")
async def repair_personal_numbers(ctx: CronContext) -> OrgNumberRepairRun:
  async with AsyncSessionMaker() as session:
    run = await repair_individual_org_numbers(
      session,
      apply=True,
      deadline=ctx.started_at + RUN_BUDGET_MS,
      actor_label="cron customer-personal-number-repair",
      checkpoint=session.commit,
    )
  ctx.log.info(
    "customer personal number repair run finished",
    individuals=run.individuals,
    companies=run.companies,
    counts=run.counts,
    written=run.written,
    changedUnderneath=run.changed_underneath,
    failed=run.failed,
    stopped=run.stopped,
    auditError=run.audit_error,
  )
  # Rows the run decided to write and could not. Codes and counts only: a message could quote a row.
  unwritten = sum(run.failed.values())
  if unwritten > 0:
    details: dict[str, Any] = {"unwritten": unwritten, "failedByCode": run.failed, "written": run.written, "counts": run.counts}
    message = "customer personal number repair could not write some rows"
    if _is_daily_report_run(ctx.started_at):
      ctx.log.error(message, **details)
    else:
      ctx.log.warning(message, **details)
  # The last written row has no audit row: fail the run so it is seen.
  if run.stopped == "audit_failed":
    raise RuntimeError(f"audit_log insert failed ({run.audit_error}) after {run.written} written")
  return run


@actor(actor_name="customers.personal_number_repair", priority=TaskPriority.LOW, time_limit=TIME_LIMIT_MS, max_retries=0)
async def customers_personal_number_repair() -> None:
  await repair_personal_numbers()
