"""api.documents.job_hold (src/lib/documents/jobs/hold.ts, which has no test of its own upstream): the queue holds a
document while its job runs, or waits with attempts left, and lets go after an hour of the queue not acting."""

from datetime import UTC, datetime, timedelta
from typing import Any

from api.documents.job_hold import QUEUE_HOLD_MS, job_has_attempts_left, queue_holds_document

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
NOW_MS = NOW.timestamp() * 1000


def job(status: str, *, attempts: int = 1, max_attempts: int = 5, run_after: Any = None, locked_at: Any = None) -> dict[str, Any]:
  return {"status": status, "attempts": attempts, "max_attempts": max_attempts, "run_after": run_after, "locked_at": locked_at}


def ago(minutes: float) -> datetime:
  return NOW - timedelta(minutes=minutes)


class TestQueueHoldsDocument:
  def test_the_hold_is_an_hour(self) -> None:
    assert QUEUE_HOLD_MS == 3_600_000

  def test_a_running_job_holds_while_its_lock_is_younger_than_an_hour(self) -> None:
    assert queue_holds_document(job("running", locked_at=ago(59)), NOW_MS) is True
    assert queue_holds_document(job("running", locked_at=ago(60)), NOW_MS) is False
    assert queue_holds_document(job("running", locked_at=None), NOW_MS) is False

  def test_a_queued_or_failed_job_holds_with_attempts_left_while_due_within_the_hour(self) -> None:
    for status in ("queued", "failed"):
      assert queue_holds_document(job(status, run_after=ago(59)), NOW_MS) is True
      assert queue_holds_document(job(status, run_after=NOW + timedelta(hours=4)), NOW_MS) is True
      assert queue_holds_document(job(status, run_after=ago(61)), NOW_MS) is False
      assert queue_holds_document(job(status, run_after=None), NOW_MS) is False
      assert queue_holds_document(job(status, attempts=5, run_after=ago(1)), NOW_MS) is False

  def test_a_done_job_holds_nothing(self) -> None:
    assert queue_holds_document(job("done", run_after=ago(1), locked_at=ago(1)), NOW_MS) is False

  def test_reads_an_iso_timestamp_as_postgrest_returned_it(self) -> None:
    assert queue_holds_document(job("queued", run_after=ago(5).isoformat()), NOW_MS) is True

  def test_attempts_left(self) -> None:
    assert job_has_attempts_left({"attempts": 4, "max_attempts": 5}) is True
    assert job_has_attempts_left({"attempts": 5, "max_attempts": 5}) is False
