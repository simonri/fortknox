"""Whether the job queue still holds a document's step (port of src/lib/documents/jobs/hold.ts, ported early by
documents.delta.02 for the classify backfill).

A backfill leaves the document alone while the job is running, or queued or failed with attempts left (the worker's
claim takes both; a failed job waits out its backoff, up to four hours after a provider outage, and a backfill doing
the step in between is the same work done twice).

The hold ends after an hour of the queue not acting: a job due, or locked, more than an hour ago means the worker is
not draining the queue, and the backfill is then all that is left. Without that bound a stopped worker would keep every
queued document out of the backfills for as long as it stays stopped. A job that gave up (failed, no attempts left) or
is done holds nothing.

The read backfill holds the same rule in SQL (document_backfill_candidates, document_retry_candidates): keep them alike.
"""

import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any

QUEUE_HOLD_MS = 60 * 60_000


def job_has_attempts_left(job: Mapping[str, Any]) -> bool:
  """The queue will still run the job: both claims take a job only while it has attempts left."""
  return job["attempts"] < job["max_attempts"]


def _epoch_ms(at: datetime | str) -> float:
  if isinstance(at, str):
    at = datetime.fromisoformat(at)
  return at.timestamp() * 1000


def queue_holds_document(job: Mapping[str, Any], now: float | None = None) -> bool:
  """`job` is a HeldJobRow (status, attempts, max_attempts, run_after, locked_at); `now` is epoch ms."""
  current = time.time() * 1000 if now is None else now

  def within(at: datetime | str | None) -> bool:
    return at is not None and _epoch_ms(at) > current - QUEUE_HOLD_MS

  if job["status"] == "running":
    return within(job["locked_at"])
  if job["status"] in ("queued", "failed"):
    return job_has_attempts_left(job) and within(job["run_after"])
  return False


__all__ = ["QUEUE_HOLD_MS", "job_has_attempts_left", "queue_holds_document"]
