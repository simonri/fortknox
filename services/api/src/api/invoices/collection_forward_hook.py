"""Report waiting payment and credit-note forwards to the collections provider after the request
(src/lib/collections/forward-hook.ts, invoicing.api.18).

Placeholder at the owner's target, added by bookkeeping.delta.21 (stubs/bookkeeping.csv) for the payment sync. The TS
schedules a drain with next/server's after() and does nothing outside a request, because the sync cron drains the
outbox anyway. This does nothing until invoicing ports the drain (forwarding.ts): a raising stub would fail every
storno of a customer payment, while the outbox row the DB trigger writes keeps waiting for the drain either way.
"""

from uuid import UUID


def schedule_collection_forward_drain(company_id: UUID | str | None) -> None:
  """scheduleCollectionForwardDrain."""
