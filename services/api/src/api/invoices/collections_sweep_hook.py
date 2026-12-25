"""Newly imported inbound bank rows against the invoices under collection, right after the request answers
(src/lib/collections/sweep-hook.ts).

Owner seam for invoicing.api.20 (PLAN 4.10), needed by banking.delta.18's ingest. The sweep itself is
collections_bank_sweep.py; only its queueing is missing, so nothing is scheduled: what the TS did wherever `after` was unavailable, since the nightly
sweep checks every row anyway. invoicing.api.20 queues the sweep here.
"""

from collections.abc import Sequence
from uuid import UUID


def schedule_collection_sweep(company_id: UUID | str | None, transaction_ids: Sequence[str]) -> None:
  """scheduleCollectionSweep. Never raises."""
