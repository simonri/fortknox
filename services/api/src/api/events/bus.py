"""In-process event bus (port of src/lib/events/bus.ts, PLAN 4.5).

- Core services emit, other modules subscribe (one way).
- A failing handler never fails the emitter or the other handlers, whether it raises before or after its first await;
  it is logged with eventType, handler (its consumer id), companyId and userId so it is greppable.
- emit() returns only after every handler has finished.
- Module-level singleton `event_bus`. Subscriptions are made explicitly at import time by each module's handlers
  module, all imported by `api.events.registry`, so no emit can precede them; Accounted's lazy initialisation before the
  first dispatch (lib/initialized.ts) has no counterpart (DECISIONS 2026-12-02, events.delta.01).
- A subscription is named after its consumer (`on(..., consumer_id=...)`, the ids of
  `api.events.consumer_index`), as Accounted's subscribeEventConsumers named it.
- FORTKNOX_EVENT_OUTBOX_MODE=shadow (api.events.consumer_index; off by default): after the handlers finished, the event
  is also handed to the outbox writer for its consumers other than event-log, with what each did inline. A failed or
  impossible enqueue is logged and skipped, never raised. With the mode off emit() does exactly what it did before the
  outbox existed.
- A consumer switched to the outbox (FORTKNOX_EVENT_DELIVERY_<CONSUMER>=outbox) with the mode shadow and a writer
  installed is not run inline: it is enqueued as 'deferred' and the outbox dispatcher runs it. When the enqueue fails
  the deferred consumers run inline after all: a rare duplicate beats a lost delivery. With the mode off the switch is
  ignored, logged once.

Differences from the TS, both forced by running inside the emitter's database transaction
(DECISIONS 2026-11-15, events.api.01):

- Handlers get the emitter's session as their second argument and run one after another, each in a savepoint, where
  the TS ran them concurrently (Promise.allSettled) on separate service clients: an AsyncSession is not
  concurrency-safe, and a handler's failed statement would otherwise abort the emitter's transaction. The outbox
  writer gets the session too, and runs in a savepoint of its own.
- `on(..., run_async=True)` subscribes a handler that runs in the worker instead: emit enqueues one
  `events.run_handler` job per such handler (flushed after the request commits), with the payload's wire form.
"""

import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.events.consumer_index import event_delivery, event_outbox_mode, is_indexed_consumer, outbox_consumer_ids, outbox_switched_consumer_ids
from api.events.types import EVENT_PAYLOADS, CoreEvent, EventPayload

log = create_logger("event-bus")

type EventHandler = Callable[[Any, AsyncSession | None], Awaitable[None] | None]

RUN_HANDLER_ACTOR = "events.run_handler"

type InlineResult = Literal["ok", "failed", "not_subscribed", "deferred"]
"""What a consumer did inline in the emitting request, as the shadow enqueue records it; 'deferred' when the bus did
not run it because its switch says outbox (the dispatcher runs it)."""


@dataclass(frozen=True, slots=True)
class ShadowDelivery:
  """One outbox delivery the bus asks for in shadow mode: a consumer and its inline result."""

  consumer_id: str
  inline: InlineResult


type OutboxWriter = Callable[[CoreEvent, Sequence[ShadowDelivery], AsyncSession | None], Awaitable[None]]
"""Writes an event and its deliveries to the event outbox, in the emitter's session. The bus imports no writer
itself; the outbox module installs one with `set_outbox_writer`."""


def handler_name(handler: Callable[..., Any]) -> str:
  """The subscription's consumer id, else `handler.name || 'anonymous'`: a lambda has no name of its own."""
  consumer_id = getattr(handler, "consumer_id", None)
  if isinstance(consumer_id, str) and consumer_id:
    return consumer_id
  name = getattr(handler, "__name__", "")
  return "anonymous" if not name or name == "<lambda>" else name


def handler_key(handler: Callable[..., Any]) -> str:
  return f"{getattr(handler, '__module__', '?')}:{getattr(handler, '__qualname__', handler_name(handler))}"


_NO_CONSUMERS: frozenset[str] = frozenset()


class EventBus:
  def __init__(self) -> None:
    self._handlers: dict[str, list[EventHandler]] = {}
    self._async: dict[str, list[EventHandler]] = {}
    self._by_key: dict[str, EventHandler] = {}
    self._outbox_writer: OutboxWriter | None = None
    self._ignored_switch_logged = False

  def on(self, event_type: str, handler: EventHandler, *, run_async: bool = False, consumer_id: str | None = None) -> Callable[[], None]:
    """Subscribe `handler(payload, session)` to `event_type`; returns the unsubscribe function. A handler is held
    once per event type, as the TS Set held it. `consumer_id` names the subscription (logs, the outbox's inline
    results)."""
    if event_type not in EVENT_PAYLOADS:
      raise ValueError(f"Unknown event type: {event_type}")
    if consumer_id is not None:
      handler.consumer_id = consumer_id  # type: ignore[attr-defined]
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

    mode = event_outbox_mode()
    if mode == "off":
      self._log_ignored_switches()
    deferred = self._deferred_consumers(event.type) if mode == "shadow" else _NO_CONSUMERS

    subscribed = [(handler, True) for handler in self._async.get(event.type, ())] + [(handler, False) for handler in self._handlers.get(event.type, ())]
    handlers = subscribed if not deferred else [(h, a) for h, a in subscribed if handler_name(h) not in deferred]
    results = [await self._run(event, handler, session, enqueue=is_async) for handler, is_async in handlers]

    if mode != "shadow":
      return
    enqueued = await self._enqueue_shadow(event, [h for h, _ in handlers], results, deferred, session)
    if enqueued or not deferred:
      return

    # Not in the outbox: nothing would ever run the deferred consumers. Run them here, as before the switch.
    consumers = [consumer_id for consumer_id in outbox_consumer_ids(event.type) if consumer_id in deferred]
    log.warn("event outbox enqueue failed: deferred consumers ran inline", {"eventType": event.type, "consumers": consumers})
    for handler, is_async in subscribed:
      if handler_name(handler) in deferred:
        await self._run(event, handler, session, enqueue=is_async)

  async def _run(self, event: CoreEvent, handler: EventHandler, session: AsyncSession | None, *, enqueue: bool = False) -> bool:
    """Run one handler; a failure is logged, never raised. Answers whether it succeeded."""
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
      return False
    return True

  def _deferred_consumers(self, event_type: str) -> frozenset[str]:
    """The consumers of this event type the outbox delivers instead of the bus: its outbox consumers whose switch says
    outbox, when a writer is installed (without one nothing could enqueue them). Shadow mode only."""
    if self._outbox_writer is None:
      return _NO_CONSUMERS
    return frozenset(consumer_id for consumer_id in outbox_consumer_ids(event_type) if event_delivery(consumer_id) == "outbox")

  def _log_ignored_switches(self) -> None:
    """A delivery switch set to outbox while the outbox mode is off: logged once per process."""
    if self._ignored_switch_logged:
      return
    switched = outbox_switched_consumer_ids()
    if not switched:
      return
    self._ignored_switch_logged = True
    log.warn("event delivery switch ignored: EVENT_OUTBOX_MODE is off, the consumers stay inline", {"consumers": switched})

  def set_outbox_writer(self, writer: OutboxWriter | None) -> None:
    """Set (or with None remove) what writes the event outbox. emit() calls it only when the outbox mode is shadow."""
    self._outbox_writer = writer

  async def _enqueue_shadow(
    self,
    event: CoreEvent,
    handlers: list[EventHandler],
    results: list[bool],
    deferred: frozenset[str],
    session: AsyncSession | None,
  ) -> bool:
    """Shadow mode: enqueue the event for its outbox consumers, recording what each did inline, or 'deferred' for the
    ones the bus left to the dispatcher. A consumer that ran inline but is not in the consumer index for this type
    would never get a delivery: logged. Never raises; answers whether the event is in the outbox (True too when it has
    no outbox consumer)."""
    inline: dict[str, InlineResult] = {}
    for handler, succeeded in zip(handlers, results, strict=True):
      consumer_id = handler_name(handler)
      inline[consumer_id] = "ok" if succeeded else "failed"
      if not is_indexed_consumer(event.type, consumer_id):
        log.warn("event consumer ran inline outside the consumer index", {"eventType": event.type, "consumerId": consumer_id})

    consumer_ids = outbox_consumer_ids(event.type)
    if not consumer_ids:
      return True
    writer = self._outbox_writer
    if writer is None:
      return False

    deliveries = [
      ShadowDelivery(consumer_id=consumer_id, inline="deferred" if consumer_id in deferred else inline.get(consumer_id, "not_subscribed"))
      for consumer_id in consumer_ids
    ]
    try:
      if session is not None:
        async with session.begin_nested():
          await writer(event, deliveries, session)
      else:
        await writer(event, deliveries, None)
    except Exception as err:
      log.warn("event outbox shadow enqueue failed", {"eventType": event.type, "consumers": list(consumer_ids), "error": str(err)})
      return False
    return True

  def clear(self) -> None:
    """Remove all handlers and forget the once-per-process logs (useful for testing)."""
    self._handlers.clear()
    self._async.clear()
    self._by_key.clear()
    self._ignored_switch_logged = False


async def _call(handler: EventHandler, payload: EventPayload, session: AsyncSession | None) -> None:
  result = handler(payload, session)
  if inspect.isawaitable(result):
    await result


event_bus = EventBus()
"""Module-level singleton."""
