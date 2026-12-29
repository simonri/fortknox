"""The SIE import worker's decisions, on calls recorded in place of the database (src/lib/import/__tests__/
sie-job-worker-after-completion, -continuity, -lost-lease, -reclaim, -stall and -taken-source-voucher.test.ts).
The worker on the real tables is test_pg_sie_job_run.py's."""

from collections.abc import Callable
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from api.bookkeeping import engine
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.service import BookkeepingDatabaseError, SIESourceVoucherTakenError, sie_source_voucher_taken
from api.settings import settings
from api.sie import continuity, import_learning, job_contract, service
from api.sie import job_preparation as preparation
from api.sie import job_rpc as rpc
from api.sie import job_worker as worker
from api.tests.import_export.sie_files import mapping
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

NOW = 1_794_470_400_000.0
SESSION = AsyncMock()
JOB_ID, COMPANY_ID = "0f8fad5b-d9cb-469f-a165-70867728950e", "7c9e6679-7425-40de-944b-e07fc1f90ae7"
ABOUT = {"companyId": COMPANY_ID, "importId": JOB_ID}


def make_job(**over: Any) -> dict[str, Any]:
  return {
    "id": JOB_ID,
    "company_id": COMPANY_ID,
    "job_kind": "import",
    "job_state": "running",
    "job_phase": "vouchers",
    "job_attempt": 3,
    "worker_id": "worker-1",
    "consecutive_failures": 0,
    "chunks_done": 4,
    "chunks_total": 10,
    "manifest": {},
    **over,
  }


def events(logs: Any, level: str) -> list[dict[str, Any]]:
  return [{key: value for key, value in entry.items() if key not in ("log_level", "exc_info")} for entry in logs if entry["log_level"] == level]


class Calls:
  """The worker's database calls by name, each answering what a test gives it (None otherwise)."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.made: list[tuple[str, tuple[Any, ...]]] = []
    self._monkeypatch = monkeypatch
    for name in (
      "claim_sie_import_job",
      "sweep_stalled_sie_import_jobs",
      "yield_sie_import_job",
      "record_sie_job_failure",
      "fail_sie_preparation",
      "stop_sie_import_job",
      "set_sie_import_audit_mode",
    ):
      self.answer(name, [] if name.startswith("sweep") else None)
    self.answer("import_sie_chunk", {}, on=service)

  def answer(self, name: str, answer: Any, on: Any = rpc) -> None:
    async def call(_session: Any, *args: Any) -> Any:
      self.made.append((name, args))
      if isinstance(answer, Exception):
        raise answer
      return answer

    call.__name__ = name
    self._monkeypatch.setattr(on, name, call)

  @property
  def names(self) -> list[str]:
    return [name for name, _ in self.made]

  def to(self, name: str) -> list[tuple[Any, ...]]:
    return [args for called, args in self.made if called == name]


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
  return Calls(monkeypatch)


class TestAfterCompletion:
  """finishCompletedSIEImport: the learning and the bank sweep stay inside the run's time, the one nothing can rerun first."""

  @pytest.fixture
  def order(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    order: list[str] = []

    def step(name: str) -> Callable[..., Any]:
      async def run(*args: Any) -> None:
        order.append(name if name == "sweep" else f"learn until {args[3] - NOW:.0f}")

      return run

    monkeypatch.setattr(job_contract, "now_ms", lambda: NOW)
    monkeypatch.setattr(import_learning, "learn_from_completed_sie_import", step("learn"))
    monkeypatch.setattr(service, "sweep_bank_rows_after_sie_import", step("sweep"))
    return order

  @staticmethod
  async def finish(deadline: float) -> tuple[tuple[bool, bool], Any]:
    learning = worker.FinalizeLearning(completed=True, vouchers=[{"series": "A", "number": 1}])
    with capture_logs() as logs:
      done = await worker.finish_completed_sie_import(SESSION, make_job(job_state="completed"), learning, deadline)
    return done, logs

  async def test_with_time_left_it_learns_and_then_sweeps(self, order: list[str]) -> None:
    done, logs = await self.finish(NOW + 120_000)
    assert order == [f"learn until {120_000 + worker.AFTER_COMPLETION_GRACE_MS}", "sweep"]
    assert done == (True, True)
    assert events(logs, "error") == []

  async def test_near_the_end_the_sweep_is_left_to_the_cron(self, order: list[str]) -> None:
    done, logs = await self.finish(NOW + worker.AFTER_COMPLETION_MIN_MS - 1)
    assert [step.split()[0] for step in order] == ["learn"]
    assert done == (True, False)
    assert events(logs, "info") == [{"event": "post-import bank sweep left to the next cron run", **ABOUT}]
    assert events(logs, "error") == []

  async def test_past_most_of_the_grace_the_learning_is_skipped_and_reported(self, order: list[str]) -> None:
    done, logs = await self.finish(NOW - 15_000)
    assert order == []
    assert done == (False, False)
    message = "SIE import learning skipped: the run was out of time, and nothing runs it later"
    assert events(logs, "error") == [{"event": message, "alert": True, **ABOUT, "vouchers": 1}]

  async def test_a_job_this_run_did_not_complete_gets_neither(self, order: list[str]) -> None:
    assert await worker.finish_completed_sie_import(SESSION, make_job(), worker.FinalizeLearning(), NOW + 120_000) == (False, False)
    assert order == []


class TestContinuity:
  """carriedForwardContinuity: the file's #UB -1 is read back from the metadata groups, since the snapshot's root is emptied."""

  MAPPINGS = tuple(mapping(account, account) for account in ("1730", "1930", "2990"))
  # The books carry the previous year forward; the file's #IB moved 500 onto 1730 and 2990.
  DIFFERENCES = (
    {"account": "1730", "file": 700, "books": 200, "difference": -500},
    {"account": "2990", "file": -1500, "books": -1000, "difference": 500},
  )
  PREVIOUS_YEAR = (
    {"yearIndex": -1, "account": "1730", "amount": 200},
    {"yearIndex": -1, "account": "1930", "amount": 5000},
    {"yearIndex": -1, "account": "2990", "amount": -1000},
    {"yearIndex": 0, "account": "1930", "amount": 5100},
  )

  @pytest.fixture
  def reads(self, monkeypatch: pytest.MonkeyPatch) -> tuple[AsyncMock, AsyncMock]:
    differences, closing = AsyncMock(return_value=[*self.DIFFERENCES]), AsyncMock(return_value=[*self.PREVIOUS_YEAR])
    monkeypatch.setattr(continuity, "diagnose_carried_forward_differences", differences)
    monkeypatch.setattr(preparation, "read_sie_closing_balances", closing)
    return differences, closing

  async def compare(self, *, prior_activity: bool = True) -> Any:
    opening = [("1730", 700), ("1930", 5000), ("2990", -1500)]
    stated = [{"account": account, "amount": amount, "yearIndex": 0} for account, amount in opening]
    manifest = {"prior_activity": prior_activity, "effectiveOpeningBalances": stated}
    job = make_job(fiscal_period_id="period-2019", fiscal_year_start="2019-01-01", manifest=manifest)
    session = MagicMock()  # begin_nested() is an async context manager, not a coroutine.
    session.begin_nested.return_value.__aexit__.return_value = False
    return await worker.carried_forward_continuity(session, job, self.MAPPINGS)

  async def test_the_files_ib_is_named_as_the_side_that_is_off(self, reads: tuple[AsyncMock, AsyncMock]) -> None:
    assert await self.compare() == ([*self.DIFFERENCES], True)
    assert reads[1].await_args.args[1]["id"] == JOB_ID

  async def test_unreadable_closing_balances_cost_only_the_sentence(self, reads: tuple[AsyncMock, AsyncMock]) -> None:
    reads[1].side_effect = RuntimeError("SIE metadata checkpoint missing")
    assert await self.compare() == ([*self.DIFFERENCES], False)

  async def test_nothing_is_read_when_the_books_agree(self, reads: tuple[AsyncMock, AsyncMock]) -> None:
    reads[0].return_value = []
    assert await self.compare() == ([], False)
    reads[1].assert_not_awaited()

  async def test_an_import_that_booked_the_files_own_ib_is_not_compared(self, reads: tuple[AsyncMock, AsyncMock]) -> None:
    assert await self.compare(prior_activity=False) == ([], False)
    reads[0].assert_not_awaited()


LOST_LEASE = RpcError("SIE worker lease or attempt is stale", "55000")


class TestLostLease:
  """A hand-over, not a failure: the run that holds the lease carries the job on."""

  async def test_a_warning_and_no_recorded_failure(self, calls: Calls) -> None:
    calls.answer("claim_sie_import_job", make_job())
    calls.answer("import_sie_chunk", LOST_LEASE, on=service)
    with capture_logs() as logs:
      await worker.run_sie_worker(SESSION, import_id=JOB_ID)
    assert events(logs, "error") == []
    assert events(logs, "warning") == [
      {"event": "SIE worker lost the job lease; the run that holds it carries the job on", **ABOUT, "phase": "vouchers"},
    ]
    assert calls.names == ["claim_sie_import_job", "import_sie_chunk"]

  async def test_a_warning_too_from_a_step_of_the_job_itself(self, calls: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SIE_IMPORT_CHUNK_AUDIT", "true")
    calls.answer("claim_sie_import_job", make_job(job_state="preparing", job_phase="prepare", chunks_done=0))
    calls.answer("set_sie_import_audit_mode", LOST_LEASE)
    with capture_logs() as logs:
      await worker.run_sie_worker(SESSION, import_id=JOB_ID)
    assert events(logs, "error") == []
    assert [entry["phase"] for entry in events(logs, "warning")] == ["prepare"]
    assert calls.names == ["claim_sie_import_job", "set_sie_import_audit_mode"]

  async def test_any_other_failure_alerts_and_is_recorded(self, calls: Calls) -> None:
    calls.answer("claim_sie_import_job", make_job())
    calls.answer("import_sie_chunk", RpcError("canceling statement due to statement timeout", "57014"), on=service)
    with capture_logs() as logs:
      await worker.run_sie_worker(SESSION, import_id=JOB_ID)
    assert events(logs, "error") == [{"event": "SIE job requires recovery", "alert": True, **ABOUT, "phase": "vouchers", "error": ANY}]
    assert calls.names == ["claim_sie_import_job", "import_sie_chunk", "record_sie_job_failure"]


class TestReclaim:
  """accounted#115: a job claimed again and again without finishing."""

  @staticmethod
  def reported(**over: Any) -> list[dict[str, Any]]:
    with capture_logs() as logs:
      worker.report_repeated_reclaim(make_job(**{"job_state": "finalizing", "job_phase": "finalize", "chunks_done": 3, "chunks_total": 3, **over}))
    return events(logs, "error")

  async def test_quiet_for_as_many_claims_as_a_finished_import_takes(self) -> None:
    assert self.reported(job_attempt=4) == []
    assert self.reported(job_attempt=worker.RECLAIM_ALERT_ATTEMPTS - 1) == []

  async def test_a_large_year_may_take_more_claims(self) -> None:
    large = {"chunks_done": 400, "chunks_total": 750}
    assert worker.sie_reclaim_alert_attempts(make_job(**large)) == worker.RECLAIM_ALERT_ATTEMPTS + 30
    assert self.reported(**large, job_attempt=worker.RECLAIM_ALERT_ATTEMPTS) == []
    assert len(self.reported(**large, job_attempt=worker.RECLAIM_ALERT_ATTEMPTS + 30)) == 1

  async def test_a_duplicate_repair_keeps_the_flat_threshold(self) -> None:
    repair = {"job_kind": "duplicate_repair", "chunks_done": 10, "chunks_total": 5000}
    assert worker.sie_reclaim_alert_attempts(make_job(**repair)) == worker.RECLAIM_ALERT_ATTEMPTS
    assert len(self.reported(**repair, job_attempt=worker.RECLAIM_ALERT_ATTEMPTS)) == 1

  async def test_a_job_that_never_finishes_is_logged_though_no_failure_was_counted(self) -> None:
    assert self.reported(job_attempt=worker.RECLAIM_ALERT_ATTEMPTS) == [
      {
        "event": "SIE job reclaimed repeatedly without finishing",
        "alert": True,
        **ABOUT,
        "state": "finalizing",
        "phase": "finalize",
        "attempt": worker.RECLAIM_ALERT_ATTEMPTS,
        "consecutiveFailures": 0,
        "chunksDone": 3,
        "chunksTotal": 3,
      }
    ]


def stalled(**over: Any) -> dict[str, Any]:
  return {
    **ABOUT,
    "jobKind": "import",
    "phase": "vouchers",
    "state": "reconciling",
    "outcome": "retrying",
    "reason": "lease_lapsed",
    "consecutiveFailures": 1,
    "attempt": 4,
    "holdReleased": False,
    **over,
  }


class TestStallSweep:
  """accounted#115. The TS's warning for a database without the function has no counterpart: here it is part of the code."""

  async def test_every_counted_job_is_logged(self, calls: Calls) -> None:
    jobs = [
      stalled(),
      stalled(importId="import-2", outcome="failed", reason="actor_not_member", state="failed", holdReleased=True),
      stalled(importId="import-3", outcome="paused", reason="yielded_without_progress", state="paused", consecutiveFailures=32),
    ]
    calls.answer("sweep_stalled_sie_import_jobs", jobs)
    with capture_logs() as logs:
      assert await worker.sweep_stalled_sie_jobs(SESSION) == jobs
    told = (
      "SIE job run ended without progress; counted as a failure",
      "SIE job actor can no longer write in the company; the job is stopped",
      "SIE job kept ending without progress; the job is stopped",
    )
    assert events(logs, "error") == [{"event": message, "alert": True, **job} for message, job in zip(told, jobs, strict=True)]
    assert events(logs, "warning") == []

  async def test_quiet_when_nothing_stalled(self, calls: Calls) -> None:
    with capture_logs() as logs:
      assert await worker.sweep_stalled_sie_jobs(SESSION) == []
    assert logs == []

  @pytest.mark.parametrize("failure", [RpcError("canceling statement due to statement timeout", "57014"), TypeError("connection lost")])
  async def test_a_failed_sweep_is_reported_and_never_raises(self, calls: Calls, failure: Exception) -> None:
    calls.answer("sweep_stalled_sie_import_jobs", failure)
    with capture_logs() as logs:
      assert await worker.sweep_stalled_sie_jobs(SESSION) == []
    assert events(logs, "error") == [{"event": "SIE stall sweep failed; stalled jobs are judged on the next run", "error": str(failure)}]

  async def test_the_cron_sweeps_before_its_first_claim(self, calls: Calls) -> None:
    assert await worker.run_sie_worker(SESSION) == {"jobs": 0, "chunks": 0}
    assert calls.names == ["sweep_stalled_sie_import_jobs", "claim_sie_import_job"]

  async def test_a_run_for_one_job_claims_it_without_sweeping(self, calls: Calls) -> None:
    await worker.run_sie_worker(SESSION, import_id=JOB_ID)
    assert calls.names == ["claim_sie_import_job"]

  async def test_it_still_claims_when_the_sweep_fails(self, calls: Calls) -> None:
    calls.answer("sweep_stalled_sie_import_jobs", RpcError("boom", "XX000"))
    await worker.run_sie_worker(SESSION)
    assert calls.names == ["sweep_stalled_sie_import_jobs", "claim_sie_import_job"]

  async def test_a_paused_worker_claims_nothing(self, calls: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SIE_IMPORT_WORKER_PAUSED", "true")
    assert await worker.run_sie_worker(SESSION) == {"jobs": 0, "chunks": 0}
    assert calls.names == []


TAKEN = SIESourceVoucherTakenError('duplicate key value violates unique constraint "journal_import_source_owned_idx"', "A762")


class TestTakenSourceVoucher:
  """A chunk refused because a voucher has the source series and number of another verifikat of the year is refused on every
  try. The TS's fallback for a database without stop_sie_import_job has no counterpart."""

  @staticmethod
  def refuse(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    monkeypatch.setattr(engine, "commit_sie_import_chunk", AsyncMock(side_effect=error))

  async def test_the_job_is_stopped_at_once_naming_the_voucher(self, calls: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    calls.answer("claim_sie_import_job", make_job(chunks_total=9))
    calls.answer("stop_sie_import_job", "paused")
    self.refuse(monkeypatch, TAKEN)
    assert await worker.run_sie_worker(SESSION, import_id=JOB_ID) == {"jobs": 1, "chunks": 0}
    sentence = (
      "Verifikation A762 har samma serie och nummer som en annan verifikation i räkenskapsåret, i filen eller redan bokförd. "
      + "Två verifikationer kan inte ha samma serie och nummer i ett räkenskapsår, så importen har stoppats."
    )
    assert calls.to("stop_sie_import_job") == [(COMPANY_ID, JOB_ID, "worker-1", 3, sentence)]
    assert calls.to("record_sie_job_failure") == []

  async def test_any_other_failure_is_recorded_for_a_retry(self, calls: Calls) -> None:
    calls.answer("claim_sie_import_job", make_job())
    calls.answer("import_sie_chunk", RpcError("canceling statement due to statement timeout", "57014"), on=service)
    await worker.run_sie_worker(SESSION, import_id=JOB_ID)
    reason = 'Database operation "import_sie_chunk" failed: canceling statement due to statement timeout'
    assert calls.to("record_sie_job_failure") == [(COMPANY_ID, JOB_ID, "worker-1", 3, reason)]
    assert calls.to("stop_sie_import_job") == []

  async def test_the_reason_reads_as_a_sentence_without_a_voucher(self) -> None:
    assert worker.taken_source_voucher_reason(SIESourceVoucherTakenError("x", None)).startswith("En verifikation har samma serie och nummer som en annan")


INDEX_REFUSAL = {
  "code": "23505",
  "message": 'duplicate key value violates unique constraint "journal_import_source_owned_idx"',
  "details": "Key (company_id, fiscal_period_id, source_voucher_series, source_voucher_number)=(11111111-1111-4111-8111-111111111111, "
  + "22222222-2222-4222-8222-222222222222, A, 762) already exists.",
}


class TestSourceVoucherTaken:
  async def test_the_voucher_is_read_from_the_unique_violation(self) -> None:
    taken = sie_source_voucher_taken(INDEX_REFUSAL)
    assert isinstance(taken, BookkeepingDatabaseError)
    assert (taken.voucherRef, str(taken)) == ("A762", f'Database operation "import_sie_chunk" failed: {INDEX_REFUSAL["message"]}')
    unnamed = sie_source_voucher_taken({**INDEX_REFUSAL, "details": None})
    assert unnamed is not None
    assert unnamed.voucherRef is None

  @pytest.mark.parametrize(
    ("code", "message"),
    [
      ("23505", 'duplicate key value violates unique constraint "journal_import_batch_ordinal_idx"'),
      ("23505", "SIE conflicting voucher A762"),
      ("57014", "canceling statement due to statement timeout"),
      ("55P03", "SIE platform write capacity is busy"),
    ],
  )
  async def test_any_other_failure_is_not_this_refusal(self, code: str, message: str) -> None:
    assert sie_source_voucher_taken({"code": code, "message": message}) is None
