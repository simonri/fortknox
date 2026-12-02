"""Background jobs of the event bus.

- `events.cleanup`: the nightly event cleanup (replaces GET /api/events/cleanup/cron, PLAN 4.5; api.events.service).
  Daily at 02:00 UTC, as the TS route's schedule (`0 2 * * *`, Vercel crons run in UTC).
- `events.run_handler`: runs one `run_async=True` subscriber in the worker (api.events.bus).
"""

import time
from datetime import UTC
from typing import Any
from uuid import UUID

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.events import registry as _registry  # noqa: F401 (the subscriptions events.run_handler looks up)
from api.events import service
from api.events.bus import event_bus
from api.events.types import EVENT_PAYLOADS
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor


class EventsCleanupFailed(RuntimeError):
  """A step of the cleanup failed (the TS route's errorResponse): the run raises after committing what it did."""


@with_cron_context("cron.events_cleanup")
async def _events_cleanup(ctx: CronContext) -> dict[str, Any]:
  started_at = time.monotonic()
  async with AsyncSessionMaker() as session:
    result = await service.cleanup_event_log(session, ctx.log, started_at=started_at)
    await session.commit()
  ctx.log.info(
    "event log cleanup summary",
    removedPersonalDetails=result.removed_personal_details,
    deletedTelemetry=result.deleted_telemetry,
    rolledUpDays=result.rolled_up_days,
    telemetryCutoff=result.telemetry_cutoff.isoformat(),
  )
  if result.deferred:
    ctx.log.error(
      "event log cleanup ran out of time; the steps left wait for the next run",
      deferred=result.deferred,
      durationMs=round((time.monotonic() - started_at) * 1000),
    )
  if result.failure is not None:
    raise EventsCleanupFailed(str(result.failure)) from result.failure
  return {
    "success": True,
    "removedPersonalDetails": result.removed_personal_details,
    "deletedTelemetry": result.deleted_telemetry,
    "rolledUpDays": result.rolled_up_days,
    **({"deferred": result.deferred} if result.deferred else {}),
  }


# The TS route's maxDuration (300 s) holds TIME_BUDGET_S plus one call in flight. A failed run is not retried: the TS
# cron answered one 500 and left the work to the next night's run.
CLEANUP_TIME_LIMIT_MS = 300_000


@actor(
  actor_name="events.cleanup",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("0 2 * * *", timezone=UTC),
  time_limit=CLEANUP_TIME_LIMIT_MS,
  max_retries=0,
)
async def events_cleanup() -> None:
  await _events_cleanup()


@actor(actor_name="events.run_handler", priority=TaskPriority.MEDIUM)
async def run_handler(key: str, event_type: str, payload: dict[str, Any]) -> None:
  handler = event_bus.handler_by_key(key)
  if handler is None:
    raise LookupError(f"No async event handler registered as {key}")
  model = EVENT_PAYLOADS[event_type].model_validate(payload)
  company_id = getattr(model, "company_id", None)
  with db_context(DBContext(company_id=UUID(company_id) if company_id else None, actor_type="system", actor_label=f"event:{event_type}")):
    async with AsyncSessionMaker() as session:
      result = handler(model, session)
      if result is not None:
        await result
      await session.commit()
