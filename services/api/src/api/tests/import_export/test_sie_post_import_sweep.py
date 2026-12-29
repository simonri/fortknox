"""The matcher run after an SIE import (port of src/lib/import/__tests__/sie-post-import-sweep.test.ts), on completed jobs and
bank rows of real Postgres. The first test runs the real matcher; the others record how it is called."""

from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.reconciliation import unattended_sweep
from api.settings import settings
from api.sie import job_rpc as rpc
from api.sie import post_import_sweep as sweeps
from api.sie.job_preparation import plain_job
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.fixtures.pg import insert_cash_account, insert_transaction
from api.tests.import_export.sie_job_kit import finish_one, job_row, row, started_job
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

YEAR = {"date_from": "2026-01-01", "date_to": "2026-12-31"}
FAILED = "post-import bank sweep failed; the import itself is unaffected"


@pytest_asyncio.fixture
async def session(worker_session: AsyncSession) -> AsyncSession:
  """The worker's session: what it commits stays when it rolls back."""
  return worker_session


class Matcher:
  """The matcher, replaced: its calls, and the outcome or the error it gives."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, str, dict[str, Any]]] = []
    self.outcome: unattended_sweep.UnattendedSweepResult | Exception = unattended_sweep.UnattendedSweepResult(
      applied=3, skipped_below_threshold=1, suggested=1, unmatched=2
    )

  async def __call__(self, _session: AsyncSession, company_id: Any, user_id: Any, **period: Any) -> unattended_sweep.UnattendedSweepResult:
    self.calls.append((str(company_id), str(user_id), period))
    if isinstance(self.outcome, Exception):
      raise self.outcome
    return self.outcome


@pytest.fixture
def matcher(monkeypatch: pytest.MonkeyPatch) -> Matcher:
  stand_in = Matcher()
  monkeypatch.setattr(unattended_sweep, "run_unattended_reconciliation_sweep", stand_in)
  return stand_in


async def completed(session: AsyncSession) -> SieJob:
  """A completed import of one verifikat: 100 kr into 1930 on 2026-02-01."""
  job = await started_job(session)
  await finish_one(job)
  await session.commit()
  return job


async def bank_row(job: SieJob, day: date = date(2026, 2, 1)) -> Any:
  cash = await job.session.scalar(text("SELECT id FROM cash_accounts WHERE company_id = :c"), {"c": job.s.company_id})
  cash = cash or await insert_cash_account(job.session, job.s.company_id, "1930", currency="SEK")
  return await insert_transaction(job.session, job.s.company_id, job.s.user_id, transaction_date=day, amount=100, cash_account_id=cash)


async def job_of(job: SieJob, **overrides: Any) -> dict[str, Any]:
  return {**plain_job(await job_row(job)), **overrides}


async def stored_sweep(job: SieJob) -> Any:
  return (await job_row(job))["bank_sweep"]


async def set_columns(job: SieJob, assignments: str) -> None:
  await job.session.execute(text(f"UPDATE sie_imports SET {assignments} WHERE id = :i"), {"i": job.id})


def fail_statement(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, fragment: str, only: str | None = None) -> None:
  """Statements holding `fragment` fail on this session (for the import `only`, when given)."""
  for method in ("scalar", "execute"):
    real: Callable[..., Any] = getattr(session, method)

    async def call(statement: Any, params: Any = None, *args: Any, _real: Callable[..., Any] = real, **kwargs: Any) -> Any:
      if fragment in str(statement) and only in (None, str((params or {}).get("i"))):
        raise RuntimeError("statement timeout")
      return await _real(statement, params, *args, **kwargs)

    monkeypatch.setattr(session, method, call)


def logged(logs: Any, level: str) -> list[dict[str, Any]]:
  return [entry for entry in logs if entry["log_level"] == level]


class TestSweepBankRowsAfterSieImport:
  async def test_links_the_bank_row_to_the_imported_verifikat(self, session: AsyncSession) -> None:
    """What the TS's pg suite says of the matcher's inputs, end to end."""
    job = await completed(session)
    transaction = await bank_row(job)
    receipt = await sweeps.sweep_bank_rows_after_sie_import(session, await job_of(job))
    assert receipt is not None
    assert (receipt["auto_linked"], receipt["errors"]) == (1, 0)
    linked = await row(
      session,
      """SELECT t.reconciliation_method, e.import_batch_id FROM transactions t JOIN journal_entries e ON e.id = t.journal_entry_id WHERE t.id = :t""",
      t=transaction,
    )
    assert linked == {"reconciliation_method": "auto_exact", "import_batch_id": job.id}

  async def test_claims_sweeps_the_year_as_the_executing_user_and_records_the_receipt(self, session: AsyncSession, matcher: Matcher) -> None:
    job = await completed(session)
    await bank_row(job)
    actor = "44444444-4444-4444-8444-444444444444"
    receipt = await sweeps.sweep_bank_rows_after_sie_import(session, await job_of(job, execution_actor_id=actor))
    assert matcher.calls == [(str(job.s.company_id), actor, YEAR)]
    assert receipt is not None
    assert receipt == {"auto_linked": 3, "suggested": 1, "unmatched": 2, "errors": 0, **YEAR, "ran_at": receipt["ran_at"]}
    assert await stored_sweep(job) == {**receipt, "state": "done", "attempt": 1}

  async def test_counts_only_open_rows_dated_in_the_year(self, session: AsyncSession, matcher: Matcher) -> None:
    job, other = await completed(session), await completed(session)
    await bank_row(job, date(2025, 12, 31))
    await bank_row(job, date(2027, 1, 1))
    await bank_row(other)
    ignored = await bank_row(job)
    await session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = :t"), {"t": ignored})
    receipt = await sweeps.sweep_bank_rows_after_sie_import(session, await job_of(job))
    assert receipt is not None
    assert receipt["skipped"] == "no_unlinked_bank_rows"
    assert matcher.calls == []

  @pytest.mark.parametrize("day", [date(2026, 1, 1), date(2026, 12, 31)])
  async def test_the_years_first_and_last_day_count(self, session: AsyncSession, matcher: Matcher, day: date) -> None:
    job = await completed(session)
    await bank_row(job, day)
    await sweeps.sweep_bank_rows_after_sie_import(session, await job_of(job))
    assert len(matcher.calls) == 1

  async def test_records_a_receipt_also_when_there_is_nothing_to_match(self, session: AsyncSession, matcher: Matcher) -> None:
    job = await completed(session)
    receipt = await sweeps.sweep_bank_rows_after_sie_import(session, await job_of(job))
    assert receipt is not None
    assert receipt == {
      "auto_linked": 0,
      "suggested": 0,
      "unmatched": 0,
      "errors": 0,
      **YEAR,
      "ran_at": receipt["ran_at"],
      "skipped": "no_unlinked_bank_rows",
    }
    assert matcher.calls == []
    assert await stored_sweep(job) == {**receipt, "state": "done", "attempt": 1}

  async def test_falls_back_to_the_import_user_and_the_sealed_year(self, session: AsyncSession, matcher: Matcher) -> None:
    job = await completed(session)
    await bank_row(job)
    sealed = {"input": {"fiscalYear": {"start": "2025-07-01", "end": "2026-06-30"}}}
    given = await job_of(job, execution_actor_id=None, fiscal_year_start=None, fiscal_year_end=None, manifest=sealed)
    await sweeps.sweep_bank_rows_after_sie_import(session, given)
    assert matcher.calls == [(str(job.s.company_id), str(job.s.user_id), {"date_from": "2025-07-01", "date_to": "2026-06-30"})]

  async def test_records_that_an_import_without_a_year_was_skipped(self, session: AsyncSession, matcher: Matcher) -> None:
    job = await completed(session)
    given = await job_of(job, fiscal_year_start=None, fiscal_year_end=None, manifest=None)
    receipt = await sweeps.sweep_bank_rows_after_sie_import(session, given)
    assert receipt is not None
    assert (receipt["skipped"], receipt["date_from"], receipt["date_to"], matcher.calls) == ("no_fiscal_year", None, None, [])

  async def test_does_nothing_while_another_run_holds_the_claim(self, session: AsyncSession, matcher: Matcher) -> None:
    job = await completed(session)
    await bank_row(job)
    assert await rpc.claim_sie_import_bank_sweep(session, job.s.company_id, job.id) is True
    held = await stored_sweep(job)
    assert await sweeps.sweep_bank_rows_after_sie_import(session, await job_of(job)) is None
    assert (await stored_sweep(job), matcher.calls) == (held, [])

  @pytest.mark.parametrize("overrides", [{"job_state": "undone"}, {"job_kind": "duplicate_repair"}], ids=["not completed", "a duplicate-repair job"])
  async def test_never_claims_for_another_job(self, session: AsyncSession, matcher: Matcher, overrides: dict[str, str]) -> None:
    job = await completed(session)
    assert await sweeps.sweep_bank_rows_after_sie_import(session, await job_of(job, **overrides)) is None
    assert await stored_sweep(job) is None

  async def test_reports_a_failed_matcher_and_leaves_the_claim_for_the_cron(self, session: AsyncSession, matcher: Matcher) -> None:
    job = await completed(session)
    await bank_row(job)
    matcher.outcome = RuntimeError("Kunde inte hämta kassakonton för avstämningssvepet")
    with capture_logs() as logs:
      assert await sweeps.sweep_bank_rows_after_sie_import(session, await job_of(job)) is None
    [error] = logged(logs, "error")
    assert error == {
      "event": FAILED,
      "log_level": "error",
      "exc_info": True,
      "error": str(matcher.outcome),
      "alert": True,
      "companyId": str(job.s.company_id),
      "importId": str(job.id),
      "claimed": True,
      "attempt": 1,
      "retried": True,
    }
    # No receipt: the claim goes stale and is retried.
    stored = await stored_sweep(job)
    assert (stored["state"], stored["attempt"]) == ("running", 1)

  async def test_says_so_when_the_failed_attempt_was_the_last(self, session: AsyncSession, matcher: Matcher) -> None:
    job = await completed(session)
    await bank_row(job)
    await set_columns(job, "bank_sweep = jsonb_build_object('state', 'running', 'attempt', 4, 'started_at', clock_timestamp() - interval '11 minutes')")
    matcher.outcome = RuntimeError("statement timeout")
    with capture_logs() as logs:
      await sweeps.sweep_bank_rows_after_sie_import(session, await job_of(job))
    [error] = logged(logs, "error")
    assert (error["claimed"], error["attempt"], error["retried"]) == (True, rpc.SIE_BANK_SWEEP_MAX_ATTEMPTS, False)
    await set_columns(job, "bank_sweep = bank_sweep || jsonb_build_object('started_at', clock_timestamp() - interval '11 minutes')")
    assert await rpc.claim_sie_import_bank_sweep(session, job.s.company_id, job.id) is False

  async def test_a_failed_claim_spends_no_attempt(self, session: AsyncSession, matcher: Matcher, monkeypatch: pytest.MonkeyPatch) -> None:
    job = await completed(session)
    given = await job_of(job)
    fail_statement(monkeypatch, session, "SET bank_sweep")
    with capture_logs() as logs:
      assert await sweeps.sweep_bank_rows_after_sie_import(session, given) is None
    [error] = logged(logs, "error")
    assert (error["claimed"], error["attempt"], error["retried"], error["error"]) == (False, None, True, "statement timeout")
    assert await stored_sweep(job) is None

  async def test_a_failed_count_runs_no_matcher(self, session: AsyncSession, matcher: Matcher, monkeypatch: pytest.MonkeyPatch) -> None:
    job = await completed(session)
    given = await job_of(job)
    fail_statement(monkeypatch, session, "open_bank_rows")
    assert await sweeps.sweep_bank_rows_after_sie_import(session, given) is None
    assert (matcher.calls, (await stored_sweep(job))["state"]) == ([], "running")

  async def test_a_dead_connection_raises_nothing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    given = await job_of(await completed(session))

    async def dead(*_args: Any, **_kwargs: Any) -> Any:
      raise ConnectionError("connection is closed")

    with monkeypatch.context() as broken:
      for method in ("execute", "scalar", "commit", "rollback"):
        broken.setattr(session, method, dead)
      assert await sweeps.sweep_bank_rows_after_sie_import(session, given) is None

  async def test_answers_the_receipt_when_only_the_recording_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The links stay: they are committed before it."""
    job = await completed(session)
    transaction = await bank_row(job)
    given = await job_of(job)
    fail_statement(monkeypatch, session, "'state', 'done'")
    with capture_logs() as logs:
      receipt = await sweeps.sweep_bank_rows_after_sie_import(session, given)
    assert receipt is not None
    assert receipt["auto_linked"] == 1
    assert [entry["event"] for entry in logged(logs, "warning")] == ["post-import bank sweep ran but its receipt was not recorded"]
    assert await session.scalar(text("SELECT journal_entry_id FROM transactions WHERE id = :t"), {"t": transaction}) is not None


class TestRunPendingSieBankSweeps:
  async def test_nominates_recent_imports_without_a_finished_receipt(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    done, unswept, running, old = [await completed(session) for _ in range(4)]
    await set_columns(done, """bank_sweep = '{"state": "done"}'""")
    assert await rpc.claim_sie_import_bank_sweep(session, running.s.company_id, running.id) is True
    await set_columns(old, "imported_at = clock_timestamp() - interval '24 hours 1 minute'")
    nominated: list[Any] = []
    real = sweeps.sweep_bank_rows_after_sie_import

    async def sweep(on: AsyncSession, job: Any) -> Any:
      nominated.append(job)
      return await real(on, job)

    monkeypatch.setattr(sweeps, "sweep_bank_rows_after_sie_import", sweep)
    # The running one is nominated too, and the claim says it is not stale yet.
    assert await sweeps.run_pending_sie_bank_sweeps(session) == {"considered": 2, "swept": 1}
    assert [job["id"] for job in nominated] == [unswept.id, running.id]
    # The listing never carries the manifest.
    assert all("manifest" not in job for job in nominated)
    assert ((await stored_sweep(unswept))["state"], await stored_sweep(old)) == ("done", None)

  async def test_an_import_just_inside_the_day_is_swept(self, session: AsyncSession) -> None:
    job = await completed(session)
    await set_columns(job, "imported_at = clock_timestamp() - interval '23 hours 59 minutes'")
    assert await sweeps.run_pending_sie_bank_sweeps(session) == {"considered": 1, "swept": 1}

  async def test_reads_the_manifest_of_an_import_without_year_columns(self, session: AsyncSession, matcher: Matcher) -> None:
    job = await completed(session)
    await bank_row(job)
    await set_columns(job, "fiscal_year_start = NULL, fiscal_year_end = NULL")
    assert await sweeps.run_pending_sie_bank_sweeps(session) == {"considered": 1, "swept": 1}
    assert [period for _, _, period in matcher.calls] == [YEAR]

  async def test_an_unreadable_manifest_is_left_for_the_next_run(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy, unswept = await completed(session), await completed(session)
    await set_columns(legacy, "fiscal_year_start = NULL, fiscal_year_end = NULL")
    await session.commit()
    fail_statement(monkeypatch, session, "SELECT manifest", only=str(legacy.id))
    assert await sweeps.run_pending_sie_bank_sweeps(session) == {"considered": 2, "swept": 1}
    assert (await stored_sweep(legacy), (await stored_sweep(unswept))["state"]) == (None, "done")

  async def test_takes_no_more_than_the_limit(self, session: AsyncSession) -> None:
    first, second = await completed(session), await completed(session)
    assert await sweeps.run_pending_sie_bank_sweeps(session, limit=1) == {"considered": 1, "swept": 1}
    assert ((await stored_sweep(first))["state"], await stored_sweep(second)) == ("done", None)

  async def test_stops_when_its_time_is_up(self, session: AsyncSession) -> None:
    await completed(session)
    assert await sweeps.run_pending_sie_bank_sweeps(session, budget_ms=0) == {"considered": 0, "swept": 0}

  async def test_honours_the_worker_pause_switch(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    job = await completed(session)
    monkeypatch.setattr(settings, "SIE_IMPORT_WORKER_PAUSED", "true")
    assert await sweeps.run_pending_sie_bank_sweeps(session) == {"considered": 0, "swept": 0}
    assert await stored_sweep(job) is None

  async def test_a_failed_listing_raises_nothing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    fail_statement(monkeypatch, session, "FROM sie_imports")
    with capture_logs() as logs:
      assert await sweeps.run_pending_sie_bank_sweeps(session) == {"considered": 0, "swept": 0}
    [warning] = logged(logs, "warning")
    assert (warning["event"], warning["message"]) == ("pending post-import bank sweeps could not be listed", "statement timeout")
