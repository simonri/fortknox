"""The accrual posting cron (replaces GET/POST /api/bookkeeping/accruals/post-due/cron, PLAN 4.5).

Daily at 05:15 UTC (Vercel's `15 5 * * *`): posts the monthly periodiseringsverifikat (source_type 'accrual') for
every pending installment whose calendar month has begun. Companies run in isolated try/except; one company's failure
never blocks the rest. Per-installment failures are recorded on the row (last_error) by the service and retried on the
next run.

Idempotency: posting flips the installment pending→posted with a CAS claim, so a retry (or a concurrent manual
"Bokför förfallna") can never double-book a month.

The route answered 500 `{success: false, error}` when the due-installment read failed; the actor raises instead, so
the worker records the failed run. Its summary (`total, succeeded, failed, failures, results`) is the actor's return
value and its last log line.
"""

from dataclasses import dataclass, field
from datetime import UTC
from typing import Any
from uuid import UUID

from sqlalchemy import text

from api.bookkeeping import accruals_service
from api.bookkeeping.accruals_compute import first_of_month
from api.common.cron_context import CronContext, CronFailure, CronItemContext, with_cron_context
from api.common.dates import today_iso_utc
from api.common.db import DBContext, set_session_context
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor


@dataclass(slots=True)
class AccrualPostingSummary:
  total: int
  succeeded: int
  failed: int
  failures: list[CronFailure]
  results: list[dict[str, Any]] = field(default_factory=list)


async def due_company_ids(today_iso: str) -> list[UUID]:
  """The companies with a pending installment whose month has begun, in first-seen order of installment id (the
  route's paged `.order('id')` read, deduplicated)."""
  async with AsyncSessionMaker() as session:
    rows = (
      await session.execute(
        text("SELECT company_id FROM accrual_schedule_installments WHERE status = 'pending' AND period_month <= CAST(:m AS text)::date ORDER BY id ASC"),
        {"m": first_of_month(today_iso)},
      )
    ).scalars()
    return list(dict.fromkeys(rows))


@with_cron_context("cron.accrual_postings")
async def post_due_accruals(ctx: CronContext) -> AccrualPostingSummary:
  today_iso = today_iso_utc()
  try:
    company_ids = await due_company_ids(today_iso)
  except Exception:
    ctx.log.exception("failed to load due accrual installments")
    raise

  ctx.log.info("accrual posting cron starting", companyCount=len(company_ids), todayIso=today_iso)

  results: list[dict[str, Any]] = []

  async def run(company_id: UUID, item_ctx: CronItemContext) -> None:
    async with AsyncSessionMaker() as session:
      await set_session_context(session, DBContext(company_id=company_id, actor_type="cron"))
      result = await accruals_service.post_due_installments(session, company_id)
      await session.commit()
    results.append({"companyId": str(company_id), "posted": result.posted, "failed": result.failed, "skipped": result.skipped})
    if result.failed > 0:
      item_ctx.log.warning("some accrual installments failed to post", companyId=str(company_id), failed=result.failed)

  summary = await ctx.for_each("company", company_ids, run)

  ctx.log.info(
    "accrual posting cron summary",
    total=summary.total,
    succeeded=summary.succeeded,
    failed=summary.failed,
    posted=sum(r["posted"] for r in results),
  )
  return AccrualPostingSummary(total=summary.total, succeeded=summary.succeeded, failed=summary.failed, failures=summary.failures, results=results)


@actor(
  actor_name="bookkeeping.accruals_post_due",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("15 5 * * *", timezone=UTC),
)
async def bookkeeping_accruals_post_due() -> None:
  await post_due_accruals()
