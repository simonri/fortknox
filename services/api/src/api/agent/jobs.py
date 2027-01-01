"""The assistant's cron (PLAN 4.5): Accounted's GET /api/agent/categorize/cron as a Dramatiq actor on the same UTC schedule.

- `agent.categorize` (*/10 * * * *)  read the newest unbooked transactions that have no fresh read yet, so the transactions
                                     list and the review open with the assistant's pick already there

It writes nothing to the journal: a read is a stored proposal, the booking is still the person's click. The run is
cross-company by design, so its SQL is never company-scoped.
"""

from uuid import UUID

from api.agent.categorize import read as assistant_read
from api.agent.categorize.read import PlannedRead
from api.ai import get_ai_status
from api.common.cron_context import CronContext, CronItemContext, with_cron_context
from api.common.db import DBContext, set_session_context
from api.settings import settings
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

# The route's maxDuration: a run ends before the next one starts.
TIME_LIMIT_MS = 300_000


def _skipped(reason: str) -> dict[str, object]:
  return {"success": True, "skipped": True, "reason": reason, "planned": 0}


async def _read_and_store(item: PlannedRead, ctx: CronItemContext) -> None:
  async with AsyncSessionMaker() as session:
    await set_session_context(session, DBContext(company_id=UUID(item.company_id), actor_type="cron"))
    made = await assistant_read.read_transaction(
      session,
      item.company_id,
      item.tx,
      entity_type=item.entity_type,
      vat_registered=item.vat_registered,
      samples=settings.ASSISTANT_READS_SAMPLES,
    )
    await assistant_read.store_read(session, item.company_id, made.read)
    await session.commit()
  ctx.log.info(
    "assistant read stored",
    companyId=item.company_id,
    transactionId=item.tx["id"],
    account=made.read["account"],
    confidence=made.read["confidence"],
    hasUnderlag=made.read["has_underlag"],
  )


@with_cron_context("cron.assistant_reads")
async def read_unbooked_transactions(ctx: CronContext) -> dict[str, object]:
  if settings.ASSISTANT_READS_MODE == "off":
    return _skipped("ASSISTANT_READS_MODE=off")
  if not get_ai_status().configured:
    return _skipped("ai_unconfigured")
  async with AsyncSessionMaker() as session:
    plan = await assistant_read.plan_assistant_reads(
      session,
      per_run=settings.ASSISTANT_READS_PER_RUN,
      per_company=settings.ASSISTANT_READS_PER_COMPANY,
      window_days=settings.ASSISTANT_READS_WINDOW_DAYS,
    )
  ctx.log.info("assistant reads planned", planned=len(plan))
  summary = await ctx.for_each("transaction", plan, _read_and_store)
  return {"success": True, "planned": len(plan), "succeeded": summary.succeeded, "failed": summary.failed}


@actor(actor_name="agent.categorize", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("*/10 * * * *"), time_limit=TIME_LIMIT_MS, max_retries=0)
async def agent_categorize() -> None:
  await read_unbooked_transactions()
