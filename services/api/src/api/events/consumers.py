"""Event consumers (port of src/lib/events/consumers.ts).

Only OutboxDeliveryContext so far, ported early by events.delta.02 for the webhook fan-out; the rest of the file lands
with events.api.03.
"""

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession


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
