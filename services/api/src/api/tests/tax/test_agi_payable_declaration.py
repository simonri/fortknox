"""Port of src/lib/deadlines/__tests__/agi-payable-declaration.test.ts (7 cases): whether a stored AGI declaration's totals may
be paid (crm#1768), the generator's check for other live runs paid out in the month, asked of a declaration already stored.

The mocked client's asserted query is the rows it must and must not find; the read the TS answered ok false raises here.
"""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tax import service as tax_service
from api.tests.tax.conftest import Database
from api.tests.tenancy.conftest import make_company
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Runs:
  def __init__(self, session: AsyncSession, db: Database, company_id: UUID) -> None:
    self.session = session
    self.db = db
    self.company_id = company_id

  async def run(self, period: tuple[int, int], payment_date: str, status: str = "approved", **values: Any) -> str:
    row = {"company_id": self.company_id, "user_id": self.db.user.id, "voucher_series": "A", "is_correction": "corrects_run_id" in values}
    return await self.db.insert("salary_runs", **row, period_year=period[0], period_month=period[1], payment_date=payment_date, status=status, **values)

  async def own(self, **values: Any) -> str:
    return await self.run((2026, 11), "2026-11-25", "booked", **values)

  async def other(self, **values: Any) -> str:
    return await self.run((2026, 10), "2026-11-05", **values)

  async def conflict(self, salary_run_id: str | None, status: str = "generated") -> dict[str, Any] | None:
    declaration = {"salary_run_id": UUID(salary_run_id) if salary_run_id else None, "status": status, "period_year": 2026, "period_month": 11}
    return await tax_service.read_agi_payment_period_conflict(self.session, self.company_id, declaration)


@pytest.fixture
def runs(session: AsyncSession, db: Database, company: UUID) -> Runs:
  return Runs(session, db, company)


async def refusal(runs: Runs, salary_run_id: str | None) -> dict[str, Any]:
  conflict = await runs.conflict(salary_run_id)
  assert conflict is not None, "expected a refusal"
  return conflict


class TestReadAgiPaymentPeriodConflict:
  async def test_lets_a_single_run_month_be_paid_asking_the_same_query_as_the_generator(self, runs: Runs, session: AsyncSession, user: User) -> None:
    own = await runs.own()
    # Outside the query: a draft, a run a correction replaced, the days either side of the month, and another company's run.
    await runs.run((2026, 7), "2026-11-05", "draft")
    await runs.run((2026, 8), "2026-11-05", "corrected")
    await runs.run((2026, 10), "2026-10-31")
    await runs.run((2026, 12), "2026-12-01")
    elsewhere = Runs(session, runs.db, await make_company(session, user))
    await elsewhere.other()
    assert await runs.conflict(own) is None

  @pytest.mark.parametrize("status", ["review", "approved", "paid", "booked"])
  @pytest.mark.parametrize("payment_date", ["2026-11-01", "2026-11-30"])
  async def test_counts_every_live_status_from_the_first_to_the_last_day_of_the_month(self, runs: Runs, status: str, payment_date: str) -> None:
    own = await runs.own()
    other = await runs.run((2026, 10), payment_date, status)
    assert (await refusal(runs, own))["details"]["other_salary_run_id"] == other

  async def test_refuses_an_unfiled_declaration_while_another_live_run_is_paid_out_in_its_month_naming_that_run(self, runs: Runs) -> None:
    own = await runs.own()
    other = await runs.other()

    conflict = await refusal(runs, own)

    assert conflict["code"] == "AGI_PAYMENT_PERIOD_CONFLICT"
    assert conflict["messageSv"] == (
      "Lönekörningen för 2026-10 med utbetalning 2026-11-05 hör också till redovisningsperiod 2026-11. "
      + "Arbetsgivardeklarationen som Fortknox har för 2026-11 räknar bara med en av körningarna, så dess belopp betalas inte från Fortknox. "
      + "Lämna in deklarationen för 2026-11 med summan av körningarna i Skatteverkets e-tjänst och betala det belopp den ger."
    )
    assert conflict["details"] == {
      "period": "2026-11",
      "other_salary_run_id": other,
      "other_run_period": "2026-10",
      "other_runs": [{"salary_run_id": other, "run_period": "2026-10", "payment_date": "2026-11-05", "status": "approved"}],
      "message": conflict["messageSv"],
    }
    assert conflict["messageEn"] == (
      "The salary run for 2026-10 paid out 2026-11-05 also belongs to reporting period 2026-11. "
      + "The employer declaration Fortknox holds for 2026-11 covers only one of the runs, so its amount is not paid from Fortknox. "
      + "File the declaration for 2026-11 with the sum of the runs in Skatteverket's e-service and pay the amount it gives."
    )

  async def test_names_every_other_run(self, runs: Runs) -> None:
    own = await runs.own()
    other = await runs.other()
    third = await runs.run((2026, 9), "2026-11-02")

    conflict = await refusal(runs, own)

    assert [r["salary_run_id"] for r in conflict["details"]["other_runs"]] == [third, other]
    assert conflict["messageSv"].startswith(
      "Lönekörningarna för 2026-09 med utbetalning 2026-11-02 och 2026-10 med utbetalning 2026-11-05 hör också till"
    )
    assert conflict["messageEn"].startswith("The salary runs for 2026-09 paid out 2026-11-02 and 2026-10 paid out 2026-11-05 also belong to")

  async def test_leaves_a_filed_declaration_alone_without_reading_a_run(self, runs: Runs, broken_statement: Callable[[str], None]) -> None:
    own = await runs.own()
    await runs.other()
    broken_statement("FROM salary_runs")
    for status in ("submitted", "accepted"):
      assert await runs.conflict(own, status) is None

  async def test_does_not_count_the_run_the_declaration_corrects_or_a_correction_of_it(self, runs: Runs) -> None:
    original = await runs.other()
    own = await runs.own(corrects_run_id=original)
    assert await runs.conflict(own) is None
    assert await runs.conflict(original) is None

  async def test_refuses_a_declaration_whose_run_is_gone_while_a_live_run_is_paid_out_in_its_month(
    self, runs: Runs, broken_statement: Callable[[str], None]
  ) -> None:
    other = await runs.other()
    assert (await refusal(runs, str(uuid4())))["details"]["other_salary_run_id"] == other
    # No run to read: only the month's live runs.
    broken_statement("SELECT id, corrects_run_id FROM salary_runs")
    assert (await refusal(runs, None))["details"]["other_salary_run_id"] == other

  @pytest.mark.parametrize("fragment", ["SELECT id, corrects_run_id FROM salary_runs", "SELECT id, status, period_year"])
  async def test_raises_when_the_run_or_the_month_cannot_be_read_so_the_caller_refuses(
    self, runs: Runs, broken_statement: Callable[[str], None], fragment: str
  ) -> None:
    own = await runs.own()
    broken_statement(fragment)
    with pytest.raises(DBAPIError, match="division by zero"):
      await runs.conflict(own)
