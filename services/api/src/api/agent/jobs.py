"""The assistant's crons and jobs (PLAN 4.5): Accounted's Vercel crons as Dramatiq actors on the same UTC schedules.

- `agent.categorize` (*/10 * * * *)         read the newest unbooked transactions that have no fresh read yet, so the
                                            transactions list and the review open with the assistant's pick already there
- `operations.expire_pending` (30 2 * * *)  close the proposals nobody answered in 30 days, recover the approvals that were
                                            cut off halfway, and stage the suggestions that run on a schedule
- `agent.community_sync` (23 * * * *)       publish what was merged into erp-mafia/accounted-skills community/, then tell each
                                            author whose page is live
- `agent.notify_community_reviewers`        mail the reviewers about a shared instruction (the after() of PATCH /api/skills/[id])

None books anything: a read and a suggestion are stored proposals, the booking is still the person's click. The crons are
cross-company by design, so their SQL is never company-scoped.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from api.agent import service
from api.agent.categorize import read as assistant_read
from api.agent.categorize.read import PlannedRead
from api.agent.pending.expire import EXPIRY_DAYS, expire_pending_operations
from api.agent.skills import community_notify, community_sync
from api.ai import get_ai_status
from api.common.cron_context import CronContext, CronItemContext, with_cron_context
from api.common.db import DBContext, set_session_context
from api.common.observability.redact import iso_string
from api.settings import settings
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

# The routes' maxDuration: a run ends before the next one starts.
TIME_LIMIT_MS = 300_000
COMMUNITY_SYNC_TIME_LIMIT_MS = 60_000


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


@with_cron_context("cron.pending_operations_expire")
async def sweep_pending_operations(ctx: CronContext) -> dict[str, object]:
  """Three sweeps, each in a transaction of its own: a failure in the recovery or the suggestions never masks the ones before
  it, and is answered as a marker with the detail in the log only."""
  cutoff = datetime.now(UTC) - timedelta(days=EXPIRY_DAYS)
  async with AsyncSessionMaker() as session:
    expired = await expire_pending_operations(session, cutoff)
    await session.commit()
  ctx.log.info("pending operations expiry summary", expired=expired, cutoff=iso_string(cutoff))

  recovery: dict[str, object]
  try:
    async with AsyncSessionMaker() as session:
      recovery = {**await service.recover_stuck_committing_operations(session, log=ctx.log)}
      await session.commit()
  except Exception:
    ctx.log.exception("pending_op_recovery sweep failed")
    recovery = {"error": "recovery_sweep_failed"}

  suggestions: dict[str, object]
  try:
    async with AsyncSessionMaker() as session:
      suggestions = {**await service.run_scheduled_suggestions(session, ctx.log)}
      await session.commit()
  except Exception:
    ctx.log.exception("scheduled suggestions sweep failed")
    suggestions = {"error": "suggestions_sweep_failed"}
  return {"success": True, "expired": expired, "cutoff": iso_string(cutoff), "recovery": recovery, "suggestions": suggestions}


@actor(actor_name="operations.expire_pending", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("30 2 * * *"), time_limit=TIME_LIMIT_MS, max_retries=0)
async def operations_expire_pending() -> None:
  await sweep_pending_operations()


@with_cron_context("cron.community_sync")
async def sync_community(ctx: CronContext) -> dict[str, object]:
  async with AsyncSessionMaker() as session:
    result = await community_sync.sync_community_from_repo(session)
    await session.commit()
  if result["skipped"]:
    ctx.log.warning("Community items skipped", skipped=result["skipped"])
  ctx.log.info(
    "Community synced",
    published=len(result["published"]),
    updated=len(result["updated"]),
    deactivated=len(result["deactivated"]),
    linked=len(result["linked"]),
    withdrawn=len(result["withdrawn"]),
  )
  async with AsyncSessionMaker() as session:
    notified = await community_notify.notify_published_authors(session)
    await session.commit()
  if notified["notified"] or notified["failed"]:
    ctx.log.info(
      "Authors told their item is published",
      notified=len(notified["notified"]),
      waiting=len(notified["waiting"]),
      failed=len(notified["failed"]),
    )
  return {**result, "notified": notified}


@actor(
  actor_name="agent.community_sync",
  priority=TaskPriority.LOW,
  cron_trigger=crontab_trigger("23 * * * *"),
  time_limit=COMMUNITY_SYNC_TIME_LIMIT_MS,
  max_retries=0,
)
async def agent_community_sync() -> None:
  await sync_community()


@actor(actor_name="agent.notify_community_reviewers", priority=TaskPriority.LOW, max_retries=0)
async def notify_community_reviewers(title: str, handle: str, kind: str, review_url: str) -> None:
  async with AsyncSessionMaker() as session:
    await community_notify.notify_reviewers_of_submission(session, title=title, handle=handle, kind=kind, review_url=review_url)
    await session.commit()
