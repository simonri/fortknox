"""Background jobs of the platform module.

- `common.cron_runs_watch`: the watch over every other scheduled job (replaces GET /api/health/cron-runs/cron, PLAN
  4.5; api.events.cron.watch). Every 10 minutes at 7-59/10 UTC, Vercel's schedule. It closes runs the worker killed at
  their time limit, records jobs the schedule did not call, copies in failed runs of the database's own scheduler, and
  mails the team one digest of what nobody has been told about yet. Safe to run twice: every write is conditional on
  the state it read, and a problem is claimed before it is reported.

The route answered 500 when the watch itself threw, so its own run was recorded as failed; the actor raises instead,
and with_cron_context records the failed run. Accounted's CRON_SECRET check has no counterpart: an actor has no caller
to authenticate.
"""

from datetime import UTC
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.cron_context import CronContext, with_cron_context
from api.common.logger import create_logger
from api.events.cron import watch
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor

CRON_WATCH_OPERATION = "cron.watch"

CRON_WATCH_TIME_LIMIT_MS = 60_000
"""The route's maxDuration (60 s): one pass is a handful of reads and at most one mail (20 s at the mail service)."""


async def run_cron_watch(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  log = create_logger(f"cron/{CRON_WATCH_OPERATION}", {"requestId": ctx.request_id, "operation": CRON_WATCH_OPERATION})
  result = (await watch.watch_cron_runs(session, log)).to_dict()
  log.info("cron watch done", result)
  return {"data": result}


@with_cron_context(CRON_WATCH_OPERATION)
async def _cron_runs_watch(ctx: CronContext) -> dict[str, Any]:
  async with AsyncSessionMaker() as session:
    return await run_cron_watch(session, ctx)


@actor(
  actor_name="common.cron_runs_watch",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("7-59/10 * * * *", timezone=UTC),
  time_limit=CRON_WATCH_TIME_LIMIT_MS,
  max_retries=0,
)
async def cron_runs_watch() -> None:
  await _cron_runs_watch()
