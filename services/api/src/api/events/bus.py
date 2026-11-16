"""In-process event bus (port of src/lib/events/bus.ts, PLAN 4.5).

- Core services emit, other modules subscribe (one way).
- A failing handler never fails the emitter or the other handlers; it is logged with eventType, handler, companyId
  and userId so it is greppable.
- Module-level singleton `event_bus`. Subscriptions are made explicitly at import time by each module's handlers
  module, all imported by `api.events.registry`, so no route can forget to initialize them.

Differences from the TS, both forced by running inside the emitter's database transaction
(DECISIONS 2026-11-15, events.api.01):

- Handlers get the emitter's session as their second argument and run one after another, each in a savepoint, where
  the TS ran them concurrently (Promise.allSettled) on separate service clients: an AsyncSession is not
  concurrency-safe, and a handler's failed statement would otherwise abort the emitter's transaction.
- `on(..., run_async=True)` subscribes a handler that runs in the worker instead: emit enqueues one
  `events.run_handler` job per such handler (flushed after the request commits), with the payload's wire form.
"""

import inspect
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.events.types import EVENT_PAYLOADS, CoreEvent, EventPayload

log = create_logger("event-bus")

type EventHandler = Callable[[Any, AsyncSession | None], Awaitable[None] | None]

RUN_HANDLER_ACTOR = "events.run_handler"


def handler_name(handler: Callable[..., Any]) -> str:
  """`handler.name || 'anonymous'`: a lambda has no name of its own."""
  name = getattr(handler, "__name__", "")
  return "anonymous" if not name or name == "<lambda>" else name


def handler_key(handler: Callable[..., Any]) -> str:
  return f"{getattr(handler, '__module__', '?')}:{getattr(handler, '__qualname__', handler_name(handler))}"


class EventBus:
  def __init__(self) -> None:
    self._handlers: dict[str, list[EventHandler]] = {}
    self._async: dict[str, list[EventHandler]] = {}
    self._by_key: dict[str, EventHandler] = {}

  def on(self, event_type: str, handler: EventHandler, *, run_async: bool = False) -> Callable[[], None]:
    """Subscribe `handler(payload, session)` to `event_type`; returns the unsubscribe function. A handler is held
    once per event type, as the TS Set held it."""
    if event_type not in EVENT_PAYLOADS:
      raise ValueError(f"Unknown event type: {event_type}")
    table = self._async if run_async else self._handlers
    handlers = table.setdefault(event_type, [])
    if handler not in handlers:
      handlers.append(handler)
    if run_async:
      self._by_key[handler_key(handler)] = handler

    def unsubscribe() -> None:
      current = table.get(event_type)
      if current is None:
        return
      if handler in current:
        current.remove(handler)
      if not current:
        del table[event_type]

    return unsubscribe

  def handler_by_key(self, key: str) -> EventHandler | None:
    return self._by_key.get(key)

  def handlers_for(self, event_type: str) -> list[EventHandler]:
    return [*self._handlers.get(event_type, ()), *self._async.get(event_type, ())]

  async def emit(self, event: CoreEvent, *, session: AsyncSession | None) -> None:
    """Run the subscribers of `event.type`. `session` is the emitter's (required, keyword-only): the event_log and
    webhook handlers write in its transaction, so an emitter without one passes None deliberately."""
    expected = EVENT_PAYLOADS.get(event.type)
    if expected is None or not isinstance(event.payload, expected):
      raise TypeError(f"Payload for {event.type} must be {expected.__name__ if expected else 'a registered payload'}")

    for handler in list(self._async.get(event.type, ())):
      await self._run(event, handler, None, enqueue=True)

    for handler in list(self._handlers.get(event.type, ())):
      await self._run(event, handler, session)

  async def _run(self, event: CoreEvent, handler: EventHandler, session: AsyncSession | None, *, enqueue: bool = False) -> None:
    try:
      if enqueue:
        from api.worker import enqueue_job

        enqueue_job(RUN_HANDLER_ACTOR, handler_key(handler), event.type, event.payload.to_wire())
      elif session is not None:
        async with session.begin_nested():
          await _call(handler, event.payload, session)
      else:
        await _call(handler, event.payload, None)
    except Exception as e:
      payload: EventPayload = event.payload
      company_id = getattr(payload, "company_id", None)
      user_id = getattr(payload, "user_id", None)
      log.error(  # noqa: TRY400 (create_logger, not logging)
        "handler failed",
        e,
        {
          "eventType": event.type,
          "handler": handler_name(handler),
          "companyId": company_id if isinstance(company_id, str) else None,
          "userId": user_id if isinstance(user_id, str) else None,
        },
      )

  def clear(self) -> None:
    """Remove all handlers (useful for testing)."""
    self._handlers.clear()
    self._async.clear()
    self._by_key.clear()


async def _call(handler: EventHandler, payload: EventPayload, session: AsyncSession | None) -> None:
  result = handler(payload, session)
  if inspect.isawaitable(result):
    await result


event_bus = EventBus()
"""Module-level singleton."""
