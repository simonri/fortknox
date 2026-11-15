"""The idempotency_keys cleanup cron (replaces GET /api/idempotency/cleanup/cron, PLAN 4.5).

Hourly at :30 (Vercel's `30 * * * *`, which runs in UTC): sweeps rows past their 24h TTL.
"""

from datetime import UTC

import structlog

from api.idempotency.service import cleanup_expired_idempotency_keys
from api.logging import Logger
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor

log: Logger = structlog.get_logger()


@actor(
  actor_name="idempotency.cleanup",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("30 * * * *", timezone=UTC),
)
async def idempotency_cleanup() -> None:
  try:
    async with AsyncSessionMaker() as session:
      deleted = await cleanup_expired_idempotency_keys(session)
  except Exception:
    log.exception("idempotency cleanup failed")
    raise
  log.info("idempotency cleanup summary", deleted=deleted)
