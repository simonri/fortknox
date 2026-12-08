"""The event consumers the outbox dispatcher may run (port of src/lib/composition/async-event-consumers.ts, step E3): the
ones that can be switched from inline delivery to the outbox, each behind its own switch (ASYNC_CONSUMER_SWITCHES,
api.events.consumer_index; tests/events/test_consumer_index.py keeps the two lists equal). Webhooks only.

The dispatcher (api.events.outbox_dispatcher) imports this list and nothing else of the consumers. Inline, the webhooks
consumer is the bus subscription api.webhooks.handler.register_webhook_handler makes; both run fan_out_event, so a
consumer runs the same code inline and from the outbox.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from api.events.consumers import ConsumerEvent, EventConsumer, EventConsumerContext, event_consumer
from api.webhooks.handler import WEBHOOK_EVENT_TYPES, fan_out_event


async def _fan_out(event: ConsumerEvent, ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  await fan_out_event(event.type, event.payload, session=session, outbox=ctx.outbox)


WEBHOOKS_EVENT_CONSUMER: EventConsumer = event_consumer(id="webhooks", owner="platform", event_types=WEBHOOK_EVENT_TYPES, handle=_fan_out)
"""One webhook_deliveries row per matching webhook of the company. From the outbox (ctx.outbox), keyed by the outbox id
and raising on a failure to retry; inline, never raising, as before."""

ASYNC_EVENT_CONSUMERS: tuple[EventConsumer, ...] = (WEBHOOKS_EVENT_CONSUMER,)
