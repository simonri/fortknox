"""Port of src/lib/salary/__tests__/run-verifikat-reversal.test.ts (11 cases, 15 expanded), on real rows. A storno of a
booked salary run's verifikat is refused before the storno (Korrigera lönekörning is the way, and its own stornos pass the
salary_run_correction option, tested with the hook list); a voucher of a run that is not booked, one the run does not
point at, and a salary_payment verifikat that names no run pass."""

from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.service import BookedSalaryRunStornoError
from api.common.error_messages import get_error_message
from api.salary.run_verifikat_reversal import assert_corrected_salary_run_verifikat_reversible, assert_salary_run_verifikat_reversible
from api.tests.bookkeeping.reverse_entry_harness import insert_entry, replica
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.salary.conftest import rename_table
from sqlalchemy.ext.asyncio import AsyncSession


class Run:
  """A booked run and the ids of the verifikat it points at (no pension verifikat)."""

  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.s = session, seeded
    self.id = str(uuid4())
    self.entries = {"salary": str(uuid4()), "avgifter": str(uuid4()), "vacation": str(uuid4())}

  async def insert(self, status: str = "booked", *, company_id: Any = None, **entries: str) -> None:
    ids = {**self.entries, **entries}
    await replica(
      self.session,
      """
        INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status, salary_entry_id,
                                 avgifter_entry_id, vacation_entry_id)
        VALUES (:id, :c, :u, 2026, 3, DATE '2026-03-25', :status, :salary, :avgifter, :vacation)
      """,
      id=self.id,
      c=company_id or self.s.company_id,
      u=self.s.user_id,
      status=status,
      **ids,
    )

  def voucher(self, entry_id: str, source_id: str | None = "") -> dict[str, Any]:
    return {"id": entry_id, "source_id": self.id if source_id == "" else source_id}

  async def check(self, voucher: dict[str, Any]) -> None:
    await assert_salary_run_verifikat_reversible(self.session, self.s.company_id, voucher)

  async def check_corrected(self, original: dict[str, Any]) -> None:
    await assert_corrected_salary_run_verifikat_reversible(self.session, self.s.company_id, original)


@pytest_asyncio.fixture
async def run(session: AsyncSession) -> Run:
  return Run(session, await seed_company(session))


class TestAssertSalaryRunVerifikatReversible:
  @pytest.mark.asyncio
  @pytest.mark.parametrize("name", ["salary", "avgifter", "vacation"])
  async def test_refuses_each_verifikat_of_a_booked_run(self, run: Run, name: str) -> None:
    await run.insert()
    with pytest.raises(BookedSalaryRunStornoError) as refusal:
      await run.check(run.voucher(run.entries[name]))
    assert refusal.value.code == "SALARY_RUN_STORNO_BOOKED"
    assert getattr(refusal.value, "salaryRunId", None) == run.id

  @pytest.mark.asyncio
  @pytest.mark.parametrize("status", ["paid", "approved", "corrected"])
  async def test_lets_a_voucher_of_a_run_that_is_not_booked_through(self, run: Run, status: str) -> None:
    """paid: a booking that stopped partway asks for its stray vouchers to be reversed (SalaryRunPartiallyBookedError)
    before it books again."""
    await run.insert(status)
    await run.check(run.voucher(run.entries["salary"]))

  @pytest.mark.asyncio
  async def test_lets_a_voucher_of_a_booked_run_through_that_the_run_does_not_point_at(self, run: Run) -> None:
    await run.insert()
    await run.check(run.voucher(str(uuid4())))

  @pytest.mark.asyncio
  async def test_lets_a_salary_payment_verifikat_through_that_names_no_run(self, run: Run) -> None:
    """Semesterår, semesterlöneskuld."""
    await run.insert()
    await run.check(run.voucher(run.entries["salary"], str(uuid4())))
    # Without a source_id nothing is read.
    await rename_table(run.session, "salary_runs")
    await run.check(run.voucher(run.entries["salary"], None))

  @pytest.mark.asyncio
  async def test_reads_company_scoped(self, run: Run) -> None:
    await run.insert(company_id=(await seed_company(run.session)).company_id)
    await run.check(run.voucher(run.entries["salary"]))

  @pytest.mark.asyncio
  async def test_raises_on_a_failed_read_unknown_is_never_reversible(self, run: Run) -> None:
    await rename_table(run.session, "salary_runs")
    with pytest.raises(RuntimeError, match="run lookup failed"):
      await run.check(run.voucher(run.entries["salary"]))

  def test_names_korrigera_lonekorning_in_swedish_and_correct_payroll_run_in_english(self) -> None:
    refusal = BookedSalaryRunStornoError("run-1")
    assert "Korrigera lönekörning" in str(get_error_message(refusal))
    assert "Correct payroll run" in str(get_error_message(refusal, locale="en"))


@pytest.mark.asyncio
class TestAssertCorrectedSalaryRunVerifikatReversible:
  async def test_refuses_when_the_run_names_the_reversed_verifikat_the_correction_corrects(self, run: Run) -> None:
    original = await insert_entry(run.session, run.s, "salary_payment", source_id=run.id, status="reversed")
    await run.insert(salary=original)
    with pytest.raises(BookedSalaryRunStornoError) as refusal:
      await run.check_corrected(run.voucher(original))
    assert getattr(refusal.value, "salaryRunId", None) == run.id

  async def test_lets_it_through_when_the_corrected_verifikat_still_stands(self, run: Run) -> None:
    """A correction moved out of a locked year."""
    original = await insert_entry(run.session, run.s, "salary_payment", source_id=run.id, status="posted")
    await run.insert(salary=original)
    await run.check_corrected(run.voucher(original))
    # The run is not read: the corrected verifikat decides first.
    await rename_table(run.session, "salary_runs")
    await run.check_corrected(run.voucher(original))

  @pytest.mark.parametrize(("status", "named"), [("corrected", True), ("booked", False)])
  async def test_lets_it_through_when_the_run_is_not_booked_or_does_not_name_the_corrected_verifikat(self, run: Run, status: str, named: bool) -> None:
    original = await insert_entry(run.session, run.s, "salary_payment", source_id=run.id, status="reversed")
    await run.insert(status, **({"salary": original} if named else {}))
    await run.check_corrected(run.voucher(original))

  async def test_reads_nothing_when_the_corrected_verifikat_names_no_run(self, run: Run) -> None:
    await rename_table(run.session, "salary_runs")
    await rename_table(run.session, "journal_entries")
    await run.check_corrected(run.voucher(str(uuid4()), None))
