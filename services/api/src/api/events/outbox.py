"""The event outbox writer and its dispatch kick (port of src/lib/events/outbox.ts, step E2: shadow mode).

api.events.registry installs write_shadow_deliveries on the event bus (install_event_outbox). With EVENT_OUTBOX_MODE=
shadow the bus calls it once per emitted event that has an outbox consumer, after every handler has settled inline: one
enqueue_event writes the event and one delivery per consumer, with what that consumer did inline
(event_deliveries.inline_result). With the mode off (the default) the bus never calls it.

The writer raises on any failure; the bus logs it ('event outbox shadow enqueue failed') and goes on, so the emitter
never sees it. It writes in the emitter's session (in a savepoint the bus opens), so the event lands with the work that
emitted it; the enqueue is bounded by ENQUEUE_TIMEOUT_MS as a statement timeout set for its statements only, since in
shadow mode it is on the emit's path. An emitter without a session gets a session of its own, committed at once.

After an enqueue that wrote something, one dispatch cycle is scheduled, coalesced, as the webhook dispatch kick does
(api.webhooks.dispatch_kick): it moves the first claim forward from the per-minute cron to seconds. Where the TS ran the
cycle after the response with next/server's after(), Fortknox enqueues the `events.dispatch_kick` actor on the request's
(or actor's) JobQueueManager, which flushes after the work committed, so the worker never claims before the deliveries
are visible; coalescing is per JobQueueManager (DECISIONS 2026-11-15, events.api.01, for the webhook kick). Outside a
JobQueueManager the cycle runs in-process as a task, coalesced by a module flag as the TS's queueMicrotask path was.
Never awaited by the emitter and never raises.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.events import repository
from api.events.bus import EventBus, ShadowDelivery, event_bus
from api.events.outbox_dispatcher import OutboxError
from api.events.types import CoreEvent

log = create_logger("event-outbox")

ENQUEUE_TIMEOUT_MS = 3000
"""Bound on the enqueue, which shadow mode adds to every emit with an outbox consumer."""

KICK_BATCH_SIZE = 50
"""Deliveries claimed by an emit-triggered cycle: one round trip, the cron takes the rest."""

KICK_ACTOR = "events.dispatch_kick"

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def install_event_outbox(bus: EventBus = event_bus) -> None:
  """Install the writer on the event bus. Called by api.events.registry; idempotent."""
  bus.set_outbox_writer(write_shadow_deliveries)


async def write_shadow_deliveries(event: CoreEvent, deliveries: Sequence[ShadowDelivery], session: AsyncSession | None) -> None:
  """Enqueue the event for these deliveries (one enqueue_event). The company is the payload's companyId when it is a
  uuid. Raises on failure."""
  if not deliveries:
    return
  if session is None:
    from api.worker import AsyncSessionMaker

    async with AsyncSessionMaker() as own:
      await write_shadow_deliveries(event, deliveries, own)
      await own.commit()
    return

  payload = event.payload.to_wire()
  company_id = payload.get("companyId")
  company = company_id if isinstance(company_id, str) and _UUID_RE.match(company_id) else None

  previous = (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one()
  await session.execute(text("SELECT set_config('statement_timeout', :t, true)"), {"t": f"{ENQUEUE_TIMEOUT_MS}ms"})
  try:
    async with session.begin_nested():
      outbox_id = await repository.enqueue_event(
        session,
        event_type=event.type,
        company_id=company,
        payload=payload,
        consumer_ids=[delivery.consumer_id for delivery in deliveries],
        inline_results={delivery.consumer_id: delivery.inline for delivery in deliveries},
      )
  except Exception as error:
    raise OutboxError("enqueue", error) from error
  finally:
    await session.execute(text("SELECT set_config('statement_timeout', :t, true)"), {"t": previous})

  # None: nothing was written (a dedupe key already in the outbox).
  if outbox_id is not None:
    kick_event_outbox_dispatch()


type DispatchFn = Callable[..., Awaitable[Any]]

_kick_pending = False
"""True while an in-process kick is scheduled but has not started."""
_tasks: set[asyncio.Task[None]] = set()


def _current_manager() -> Any:
  from api.worker import JobQueueManager

  try:
    return JobQueueManager.get()
  except RuntimeError:
    return None


async def _send_kick(*, batch_size: int, max_batches: int) -> None:
  """No JobQueueManager: hand the cycle to the worker directly."""
  import dramatiq

  dramatiq.get_broker().get_actor(KICK_ACTOR).send()


def kick_event_outbox_dispatch(dispatch_impl: DispatchFn | None = None) -> None:
  """Schedule one dispatch cycle after the current work. Returns at once; never raises."""
  global _kick_pending
  try:
    manager = _current_manager() if dispatch_impl is None else None
    if manager is not None:
      if any(job[0] == KICK_ACTOR for job in manager._enqueued_jobs):
        return
      manager.enqueue_job(KICK_ACTOR)
      return

    if _kick_pending:
      return
    _kick_pending = True
    dispatch = dispatch_impl or _send_kick

    async def run() -> None:
      global _kick_pending
      # Cleared first: a kick scheduled while this cycle runs gets its own slot, and a cycle that dies cannot wedge the
      # flag on.
      _kick_pending = False
      try:
        await dispatch(batch_size=KICK_BATCH_SIZE, max_batches=1)
      except Exception as err:
        # The cron claims every delivery this kick did not finish.
        log.warn("emit-triggered event outbox dispatch failed; the cron will retry", {"error": str(err)})

    try:
      task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
      _kick_pending = False
      return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
  except Exception as err:
    log.warn("event outbox dispatch kick could not be scheduled; the cron will retry", {"error": str(err)})


def reset_outbox_kick_for_tests() -> None:
  global _kick_pending
  _kick_pending = False
