"""Port of src/lib/import/__tests__/sie-period-read.test.ts, on real Postgres: reading the books under a lease that no import
runs beside, and what the database answers of a lock that stops an undo (crm#1022)."""

from datetime import date
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.sie import job_admission, service
from api.sie.period_read import with_sie_external_report, with_sie_period_read
from api.tests.bookkeeping.sie_jobs import SieJob, seed_sie_job
from api.tests.fixtures.pg import scalar
from api.tests.import_export.sie_job_kit import admit, finish_one, started_job
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REPORTS = [
  "reports.balance-sheet.pdf",
  "reports.income-statement",
  "gnubok_get_balance_sheet",
  "gnubok_get_trial_balance",
  "gnubok_vat_declaration_validate",
  "measures.get",
  "measures.explain",
  "gnubok_get_measure",
  "gnubok_explain_measure",
  "unexplained.list",
  "unexplained.explain",
  "gnubok_list_unexplained",
  "gnubok_get_unexplained",
]


async def leases(job: SieJob) -> int:
  return await scalar(job.session, "SELECT count(*) FROM sie_period_read_leases WHERE company_id = :c", c=job.s.company_id)


class TestUndoLockAnswer:
  async def test_is_the_sentence_that_names_what_to_unlock(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await finish_one(job)
    assert await service.read_sie_undo_lock_refusal(session, job.s.company_id, job.id) is None
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": job.s.fiscal_period_id})
    name = await scalar(session, "SELECT name FROM fiscal_periods WHERE id = :p", p=job.s.fiscal_period_id)
    assert await service.read_sie_undo_lock_refusal(session, job.s.company_id, job.id) == (
      f"Räkenskapsåret {name} ({date(2026, 1, 1)} till {date(2026, 12, 31)}) är låst. Lås upp det under "
      + "Inställningar > Bokföring > Räkenskapsår först och försök igen."
    )

  async def test_a_failed_read_is_raised_and_never_not_locked(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(job_admission, "sie_undo_lock_refusal", AsyncMock(side_effect=RpcError("statement timeout", "57014")))
    job = await seed_sie_job(session)
    with pytest.raises(RpcError, match="statement timeout") as failed:
      await service.read_sie_undo_lock_refusal(session, job.s.company_id, job.id)
    assert failed.value.code == "57014"


class TestLease:
  @pytest.mark.parametrize("operation", REPORTS)
  async def test_an_external_report_is_refused_while_an_import_holds_a_year(self, session: AsyncSession, operation: str) -> None:
    job, read = await started_job(session), AsyncMock()
    with pytest.raises(Exception, match="SIE_IMPORT_HOLD") as refused:
      await with_sie_external_report(session, job.s.company_id, operation, read)
    assert getattr(refused.value, "code", None) == "CONFLICT"
    read.assert_not_awaited()

  @pytest.mark.parametrize("operation", ["gnubok_sie_import_status", "gnubok_list_accounts", "imports.sie.create", "measures.list", "gnubok_list_measures"])
  async def test_what_an_import_is_recovered_with_stays_available(self, session: AsyncSession, operation: str) -> None:
    job = await started_job(session)
    assert await with_sie_external_report(session, job.s.company_id, operation, AsyncMock(return_value="available")) == "available"

  async def test_a_filing_is_not_built_while_an_import_holds_a_year(self, session: AsyncSession) -> None:
    job, read = await started_job(session), AsyncMock()
    with pytest.raises(Exception, match="SIE_IMPORT_HOLD"):
      await with_sie_period_read(session, job.s.company_id, "vat_submission", read)
    read.assert_not_awaited()
    assert await leases(job) == 0

  async def test_is_held_during_the_read_and_released_after_it(self, session: AsyncSession) -> None:
    job = await seed_sie_job(session)

    async def read() -> str:
      assert await leases(job) == 1
      with pytest.raises(RpcError) as refused:
        async with session.begin_nested():
          await admit(job)
      assert refused.value.code == "55000"
      return "complete"

    assert await with_sie_period_read(session, job.s.company_id, "sie_export", read) == "complete"
    assert await leases(job) == 0

  @pytest.mark.parametrize("fails", [False, True], ids=["expired", "failed read"])
  async def test_a_read_that_ran_out_or_failed_is_discarded_and_its_lease_released(self, session: AsyncSession, *, fails: bool) -> None:
    job = await seed_sie_job(session)

    async def read() -> Any:
      if fails:
        raise ValueError("partial read")
      await session.execute(text("UPDATE sie_period_read_leases SET expires_at = now() - interval '1 minute' WHERE company_id = :c"), {"c": job.s.company_id})
      return "partial"

    with pytest.raises(Exception, match="partial read" if fails else "snapshot expired"):
      await with_sie_period_read(session, job.s.company_id, "sie_export", read)
    assert await leases(job) == 0
