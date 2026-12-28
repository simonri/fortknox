"""Port of src/lib/collections/sweep-hook.ts: check newly imported inbound bank rows against the company's invoices under collection
(collections_bank_sweep.py) right after the current request committed, instead of at the nightly run: a customer who paid must stop the
provider's next letter.

Where the TS ran the sweep after the response (next/server's after()), here it is the `invoices.collection_sweep` job on the request's
(or actor's) JobQueueManager, flushed once the work committed, so the bank rows are visible to it.
"""

from collections.abc import Sequence
from uuid import UUID

from api.invoices.collection_forward_hook import current_queue

SWEEP_ACTOR = "invoices.collection_sweep"


def schedule_collection_sweep(company_id: UUID | str | None, transaction_ids: Sequence[str]) -> None:
  """scheduleCollectionSweep: called by the bank ingest for every batch it inserted. Cheap for a company without an open case: the
  sweep's first query is one indexed lookup that comes back empty. Outside a request or an actor (scripts, unit tests) this does
  nothing: the nightly sweep checks every row anyway."""
  if not company_id or not transaction_ids:
    return
  queue = current_queue()
  if queue is not None:
    queue.enqueue_job(SWEEP_ACTOR, str(company_id), [str(transaction_id) for transaction_id in transaction_ids])
