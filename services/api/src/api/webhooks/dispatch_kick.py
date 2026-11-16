"""Emit-triggered webhook dispatch kick (port of src/lib/webhooks/dispatch-kick.ts).

Without it the floor on delivery latency is the per-minute cron: a delivery enqueued one second after a tick waits the
remaining 59. So once the fan-out has inserted delivery rows, one dispatch cycle is scheduled at once; the cron stays
the retry and sweep path, this only moves the FIRST attempt forward.

Three properties, all load-bearing:

1. Never awaited by the emitter: `kick_webhook_dispatch()` is synchronous and returns at once, so a stranger's slow
   endpoint is never on the critical path of committing a verifikat.
2. Coalesced: a bulk operation emits once per row, and one kick covers them all.
3. Never raises.

Where the TS scheduled the cycle with next/server's after() on the same function instance, Fortknox enqueues the
`webhooks.dispatch_kick` actor on the request's (or actor's) JobQueueManager, which flushes after the work committed,
so the worker never claims before the delivery rows are visible. Coalescing is per JobQueueManager (one request or one
actor run) instead of per process: a flag set in the API process could never be cleared by a cycle that runs in the
worker (DECISIONS 2026-11-15, events.api.01). Outside a JobQueueManager (scripts, tests) the cycle runs in-process as a
task, coalesced by a module flag exactly as the TS's queueMicrotask path was.

Delivery stays at-least-once: the claim is FOR UPDATE SKIP LOCKED, and every attempt re-checks ownership before POSTing.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from api.common.logger import create_logger

log = create_logger("webhooks/dispatch-kick")

KICK_BATCH_SIZE = 5
"""Deliveries claimed per emit-triggered cycle: far below the cron's 50, so a backlog cannot turn one request's tail into
a minute of work. Anything beyond is the cron's job."""

KICK_ACTOR = "webhooks.dispatch_kick"

type DispatchFn = Callable[..., Awaitable[Any]]

_kick_pending = False
_tasks: set[asyncio.Task[None]] = set()


def _current_manager() -> Any:
  from api.worker import JobQueueManager

  try:
    return JobQueueManager.get()
  except RuntimeError:
    return None


async def _send_kick(*, batch_size: int) -> None:
  """No JobQueueManager: hand the cycle to the worker directly."""
  import dramatiq

  dramatiq.get_broker().get_actor(KICK_ACTOR).send()


def kick_webhook_dispatch(dispatch_impl: DispatchFn | None = None) -> None:
  """Schedule one webhook dispatch cycle after the current work. Returns immediately; never raises."""
  global _kick_pending
  try:
    manager = _current_manager() if dispatch_impl is None else None
    if manager is not None:
      # Coalesced per manager: its queue is flushed (and emptied) when the request or actor run ends.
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
      # Cleared first, not last: a kick scheduled while this cycle runs targets rows this cycle may already have passed,
      # so it deserves its own slot; and a cycle that dies mid-flight cannot wedge the flag on.
      _kick_pending = False
      try:
        await dispatch(batch_size=KICK_BATCH_SIZE)
      except Exception as err:
        # The cron retries every one of these rows: a failed kick is latency, never a lost delivery.
        log.warn("emit-triggered webhook dispatch failed; cron will retry", {"error": str(err)})

    try:
      task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
      # No running loop: nothing can be scheduled; the cron picks the rows up.
      _kick_pending = False
      return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
  except Exception as err:
    log.warn("webhook dispatch kick could not be scheduled; cron will retry", {"error": str(err)})


def reset_kick_state_for_tests() -> None:
  global _kick_pending
  _kick_pending = False
