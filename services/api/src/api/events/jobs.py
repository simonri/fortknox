"""Background jobs of the event bus.

- `events.cleanup`: the event_log retention cron (replaces GET /api/events/cleanup/cron, PLAN 4.5). Daily at 02:00
  UTC, as the TS route's schedule (`0 2 * * *`, Vercel crons run in UTC).
- `events.run_handler`: runs one `run_async=True` subscriber in the worker (api.events.bus).
"""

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


@with_cron_context("cron.events_cleanup")
async def _events_cleanup(ctx: CronContext) -> dict[str, Any]:
  async with AsyncSessionMaker() as session:
    result = await service.cleanup_event_log(session)
    await session.commit()
  ctx.log.info(
    "event log cleanup summary",
    deleted=result.deleted,
    deletedDelivery=result.deleted_delivery,
    deletedTelemetry=result.deleted_telemetry,
    deliveryCutoff=result.delivery_cutoff.isoformat(),
    telemetryCutoff=result.telemetry_cutoff.isoformat(),
  )
  return {"success": True, "deleted": result.deleted, "deletedDelivery": result.deleted_delivery, "deletedTelemetry": result.deleted_telemetry}


@actor(actor_name="events.cleanup", priority=TaskPriority.LOW, cron_trigger=CronTrigger.from_crontab("0 2 * * *", timezone=UTC))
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
