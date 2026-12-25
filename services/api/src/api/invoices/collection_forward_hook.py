"""Port of src/lib/collections/forward-hook.ts: report a company's waiting payment and credit-note forwards to the collections
provider right after the current request committed, instead of at the next sync run (up to ten minutes later, while the provider
may be about to send the next letter).

The TS ran the drain after the response (next/server's after()) and kept a process-wide map of scheduled companies. Here it is
the `invoices.collection_forward_drain` job on the request's (or actor's) JobQueueManager, flushed once the work committed, so the
payment row is visible to it; one job per company and request.
"""

from typing import Any
from uuid import UUID

FORWARD_DRAIN_ACTOR = "invoices.collection_forward_drain"


def _current_queue() -> Any:
  from api.worker import JobQueueManager

  try:
    return JobQueueManager.get()
  except (RuntimeError, LookupError):  # closed, or never opened in this context
    return None


def schedule_collection_forward_drain(company_id: UUID | str | None) -> None:
  """Called wherever a payment row is written or removed or a credit note is issued. Cheap when there is nothing to send: the
  drain's first call is one indexed claim that comes back empty. A payment writer called once per row (a batch commit, a Stripe
  sync, a bulk match) schedules one drain, not one per row. Outside a request or an actor (scripts, unit tests) this does
  nothing: the sync cron drains the outbox anyway."""
  queue = _current_queue() if company_id else None
  if queue is None:
    return
  company = str(company_id)
  if not any(job[0] == FORWARD_DRAIN_ACTOR and job[1] == (company,) for job in queue._enqueued_jobs):
    queue.enqueue_job(FORWARD_DRAIN_ACTOR, company)
