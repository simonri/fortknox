"""Background jobs of the event bus.

- `events.cleanup`: the nightly event cleanup (replaces GET /api/events/cleanup/cron, PLAN 4.5; api.events.service).
  Daily at 02:00 UTC, as the TS route's schedule (`0 2 * * *`, Vercel crons run in UTC).
- `events.run_handler`: runs one `run_async=True` subscriber in the worker (api.events.bus).
- `events.dispatch`: the per-minute event outbox dispatcher (replaces GET /api/events/dispatch/cron;
  api.events.outbox_dispatcher). With EVENT_OUTBOX_MODE off it answers at once and touches nothing.
- `events.dispatch_kick`: one emit-triggered outbox cycle (api.events.outbox).
"""

import time
from datetime import UTC
from typing import Any
from uuid import UUID

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.events import outbox, outbox_dispatcher, service
from api.events import registry as _registry  # noqa: F401 (the subscriptions events.run_handler looks up)
from api.events.bus import event_bus
from api.events.consumer_index import event_outbox_mode
from api.events.types import EVENT_PAYLOADS
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor


class EventsCleanupFailed(RuntimeError):
  """A step of the cleanup failed (the TS route's errorResponse): the run raises, keeping every call it committed."""


@with_cron_context("cron.events_cleanup")
async def _events_cleanup(ctx: CronContext) -> dict[str, Any]:
  started_at = time.monotonic()
  async with AsyncSessionMaker() as session:
    result = await service.cleanup_event_log(session, ctx.log, commit=session.commit, started_at=started_at)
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


# The TS route's maxDuration (300 s). Every call the run finished is committed (api.events.service), so a run the limit
# cuts short loses only the call in flight, which the next night redoes. A failed run is not retried: the TS cron
# answered one 500 and left the work to the next night's run.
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


DISPATCH_TIME_LIMIT_MS = 60_000
"""The TS route's maxDuration (60 s): above the dispatcher's DISPATCH_BUDGET_MS (25 s), so its budget check is what ends
a cycle. Overlap with the kick an emit schedules, or with a slow previous tick, is safe: claims are FOR UPDATE SKIP LOCKED
and a finish only lands with the claim's attempt. A failed cycle is not retried: the next tick claims again."""


@with_cron_context("cron.event_outbox_dispatch")
async def _event_outbox_dispatch(ctx: CronContext) -> dict[str, Any]:
  mode = event_outbox_mode()
  if mode == "off":
    return {"data": {"mode": mode, "skipped": True}}

  async with AsyncSessionMaker() as session:
    summary = await outbox_dispatcher.dispatch_event_outbox(session)
    await session.commit()

  ctx.log.info(
    "event outbox dispatch cycle complete",
    mode=summary.mode,
    batches=summary.batches,
    claimed=summary.claimed,
    completed=summary.completed,
    ran=summary.ran,
    retried=summary.retried,
    dead=summary.dead,
    oldestAgeMs=summary.oldest_age_ms,
    notDeployed=summary.not_deployed,
  )
  return {"data": summary.to_dict()}


@actor(
  actor_name="events.dispatch",
  priority=TaskPriority.MEDIUM,
  cron_trigger=CronTrigger.from_crontab("* * * * *", timezone=UTC),
  time_limit=DISPATCH_TIME_LIMIT_MS,
  max_retries=0,
)
async def events_dispatch() -> None:
  """The per-minute event outbox dispatcher (replaces GET /api/events/dispatch/cron, PLAN 4.5)."""
  await _event_outbox_dispatch()


@actor(actor_name=outbox.KICK_ACTOR, priority=TaskPriority.HIGH, time_limit=DISPATCH_TIME_LIMIT_MS, max_retries=0)
async def events_dispatch_kick() -> None:
  """One emit-triggered cycle: one claim round trip of KICK_BATCH_SIZE (api.events.outbox)."""
  try:
    async with AsyncSessionMaker() as session:
      await outbox_dispatcher.dispatch_event_outbox(session, batch_size=outbox.KICK_BATCH_SIZE, max_batches=1)
      await session.commit()
  except Exception as err:
    # The cron claims every delivery this kick did not finish.
    outbox.log.warn("emit-triggered event outbox dispatch failed; the cron will retry", {"error": str(err)})
