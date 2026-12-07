"""Event consumers (port of src/lib/events/consumers.ts).

An event consumer is one named reaction to one or more event types. Accounted listed its core consumers in
lib/composition/event-consumers.ts and subscribed them with subscribeEventConsumers; Fortknox wires the subscriptions in
api.events.registry, in the same order, and names each after its consumer (the consumer index, api.events.consumer_index,
is the list the bus reads). Each enabled integration with event handlers is one consumer too, `ext:<extension id>`.

Delivery is the bus's: inline in the request that emits, every subscription of an event in the order the consumers were
subscribed (api.events.bus). A consumer switched to the outbox (api.events.consumer_index.event_delivery) is instead run
by the outbox dispatcher after the request, with ctx.outbox set; its handle() then raises on a failure the dispatcher
should retry.

The handler gets the session as every bus subscription does: the emitter's inline, the dispatcher's from the outbox
(also on ctx.outbox).
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.events.bus import EventBus, event_bus
from api.events.types import EventPayload


@dataclass(frozen=True, slots=True)
class OutboxDeliveryContext:
  """An outbox delivery. The outbox delivers at least once: the same delivery can run again after a crash or an expired
  lease, so what the consumer writes is keyed by outbox_id and written insert-or-ignore."""

  outbox_id: int
  """event_outbox.id: the event's idempotency key."""
  attempt: int
  """The claim's attempt, 1 on the first run."""
  session: AsyncSession
  """The session the dispatcher runs on (the TS's service-role client)."""


@dataclass(frozen=True, slots=True)
class EventConsumerContext:
  """What a delivery knows beyond the event: which consumer it is for, and whether it comes from the outbox."""

  consumer_id: str
  outbox: OutboxDeliveryContext | None = None
  """Set when the outbox dispatcher delivers the event (api.events.outbox_dispatcher); None inline."""


@dataclass(frozen=True, slots=True)
class ConsumerEvent:
  """`{ type, payload }` as a consumer receives it: the emitted payload model inline, the stored JSON from the outbox."""

  type: str
  payload: EventPayload | Mapping[str, Any]


type ConsumerHandle = Callable[[ConsumerEvent, EventConsumerContext, AsyncSession | None], Awaitable[None] | None]


@dataclass(frozen=True, slots=True)
class EventConsumer:
  id: str
  """Stable and unique: `ext:<extension id>` for an extension. Named in handler failure logs."""
  owner: str
  """The module the reaction belongs to, or the extension that brings it (`ext:<id>`)."""
  event_types: tuple[str, ...]
  handle: ConsumerHandle = field(repr=False)


def event_consumer(*, id: str, owner: str, event_types: Sequence[str], handle: ConsumerHandle) -> EventConsumer:  # noqa: A002 (the TS field name)
  """Declare a consumer (the TS eventConsumer, an identity at runtime that widened the handle's type)."""
  return EventConsumer(id=id, owner=owner, event_types=tuple(event_types), handle=handle)


def subscribe_event_consumers(consumers: Sequence[EventConsumer], bus: EventBus = event_bus) -> list[Callable[[], None]]:
  """Subscribe each consumer to each of its event types on the bus, in list order: one bus subscription per (consumer,
  event type), so a consumer runs once per event beside the others. The subscription is named after the consumer, which
  is what the bus logs when it fails. Returns the unsubscribe functions."""
  unsubscribers: list[Callable[[], None]] = []
  for consumer in consumers:
    ctx = EventConsumerContext(consumer_id=consumer.id)
    for event_type in consumer.event_types:
      unsubscribers.append(bus.on(event_type, _deliver(consumer, event_type, ctx), consumer_id=consumer.id))
  return unsubscribers


def _deliver(consumer: EventConsumer, event_type: str, ctx: EventConsumerContext) -> Callable[[EventPayload, AsyncSession | None], Awaitable[None] | None]:
  def deliver(payload: EventPayload, session: AsyncSession | None) -> Awaitable[None] | None:
    return consumer.handle(ConsumerEvent(type=event_type, payload=payload), ctx, session)

  deliver.__name__ = deliver.__qualname__ = consumer.id
  return deliver
