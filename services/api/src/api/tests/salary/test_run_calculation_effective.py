"""Port of src/lib/salary/__tests__/run-calculation-effective.test.ts (11 cases): run_salary_calculation around the
engine. The run totals use the effective figures (review-step overrides applied, an F-skatt row ignoring an avgifter
override), a row whose salary_type snapshot is stale is brought in line with the employee before it is priced, and a
row whose personnummer could not be read is left uncalculated.

The engine is mocked, as in the TS (its maths has its own tests): this file pins what the calculation does with the
engine's answer, on real rows.
"""

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.models.user import User
from api.salary import run_calculation
from api.salary.approve_run import validate_run_for_approval
from api.salary.calculation_state import run_calculation_state
from api.salary.run_calculation import RunSalaryCalculationResult, run_salary_calculation
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_run, insert_run_employee, row
from api.tests.salary.engine_support import matches
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

STEPS = [{"label": "Avgiftskategori", "formula": "Standard 31,42 %", "input": {"age": 36}, "output": None}]


def engine_result(**overrides: Any) -> dict[str, Any]:
  return {
    "grossSalary": 30000,
    "grossDeductions": 0,
    "benefitValues": 0,
    "taxableIncome": 30000,
    "taxWithheld": 7000,
    "extraTaxWithheld": 0,
    "netDeductions": 0,
    "netSalary": 23000,
    "avgifterRate": 0.3142,
    "avgifterAmount": 9426,
    "avgifterBasis": 30000,
    "avgifterCategory": "standard",
    "personnummerUnreadable": False,
    "vacationAccrual": 3600,
    "vacationAccrualAvgifter": 1131.12,
    "vacationCompensation": 0,
    "netRounding": 0,
    "totalEmployerCost": 44157.12,
    "vaxaStodRefund": None,
    "steps": [],
    **overrides,
  }


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[dict[str, Any]]]:
  """calculateSalary mocked: `engine(**overrides)` sets its answer and returns the inputs it is called with."""

  def answer(**overrides: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def calculate(params: dict[str, Any], *_args: Any) -> dict[str, Any]:
      calls.append(params)
      return engine_result(**overrides)

    monkeypatch.setattr(run_calculation, "calculate_salary", calculate)
    return calls

  return answer


class Roster:
  """A draft September 2026 run with one employee (30 000 kr a month, table 33 column 1)."""

  def __init__(self, session: AsyncSession, company: UUID, run_id: UUID, sre_id: UUID) -> None:
    self.session, self.company, self.run_id, self.sre_id = session, company, run_id, sre_id
    self.writes: list[str] = []

  @classmethod
  async def make(cls, session: AsyncSession, user: User, company: UUID, *, employee: dict[str, Any] | None = None, **sre: Any) -> "Roster":
    run_id = await insert_run(session, company, user.id, period_month=9)
    values = {
      "first_name": "Test",
      "last_name": "Testsson",
      "personnummer": "199001011234",
      "monthly_salary": 30000,
      "tax_table_number": 33,
      "tax_column": 1,
    }
    eid = await insert_employee(session, company, user.id, **{**values, **(employee or {})})
    return cls(session, company, run_id, await insert_run_employee(session, company, run_id, eid, **sre))

  async def base_line(self, item_type: str, amount: Any) -> None:
    await insert_line_item(self.session, self.company, self.sre_id, item_type=item_type, description="Rad", amount=amount, sort_order=0)

  async def base_lines(self) -> list[tuple[str, str, Decimal]]:
    lines = await self.session.execute(
      text(
        "SELECT item_type, description, amount FROM salary_line_items WHERE salary_run_employee_id = :s AND item_type IN ('monthly_salary', 'hourly_salary')"
      ),
      {"s": self.sre_id},
    )
    return [(li.item_type, li.description, li.amount) for li in lines]

  async def calculate(self) -> RunSalaryCalculationResult:
    """The calculation, its writes to the payslip's rows recorded in order as `<table>.<method>`."""
    db = self.session.get_bind().engine

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
      if found := re.match(r"\s*(INSERT INTO|DELETE FROM|UPDATE) (salary_line_items|salary_run_employees)\b", statement):
        self.writes.append(f"{found.group(2)}.{found.group(1).split()[0].lower()}")

    event.listen(db, "before_cursor_execute", record)
    try:
      return await run_salary_calculation(
        self.session, company_id=self.company, salary_run_id=str(self.run_id), log=structlog.get_logger(), request_id="req_test"
      )
    finally:
      event.remove(db, "before_cursor_execute", record)

  async def totals(self) -> dict[str, Any]:
    return await row(self.session, "salary_runs", self.run_id)

  async def payslip(self) -> dict[str, Any]:
    return await row(self.session, "salary_run_employees", self.sre_id)


class TestRunTotalsUseTheEffectiveFigures:
  async def test_applies_a_tax_and_an_avgifter_override_to_total_tax_total_net_total_avgifter_and_total_employer_cost(
    self, session: AsyncSession, user: User, company: UUID, engine: Any
  ) -> None:
    engine()
    roster = await Roster.make(session, user, company, tax_withheld_override=9000, avgifter_amount_override=8000, override_reason="Rättat")
    result = await roster.calculate()
    assert result.ok
    assert matches(
      await roster.totals(),
      {
        "total_gross": 30000,
        "total_tax": 9000,
        "total_net": 21000,
        "total_avgifter": 8000,
        "total_vacation_accrual": 3600,
        "total_employer_cost": Decimal("42731.12"),  # 30 000 + 8 000 + 3 600 + 1 131,12
      },
    )
    # The row keeps the engine's raw figures (the calculation trace).
    assert matches(await roster.payslip(), {"tax_withheld": 7000, "net_salary": 23000, "avgifter_amount": 9426})

  async def test_ignores_an_avgifter_override_on_an_f_skatt_row_as_the_agi_and_the_booking_do(
    self, session: AsyncSession, user: User, company: UUID, engine: Any
  ) -> None:
    engine(
      grossSalary=15000,
      taxableIncome=15000,
      taxWithheld=0,
      netSalary=15000,
      avgifterRate=0,
      avgifterAmount=0,
      avgifterBasis=0,
      vacationAccrual=0,
      vacationAccrualAvgifter=0,
      totalEmployerCost=15000,
    )
    f_skatt = {"f_skatt_status": "f_skatt", "tax_table_number": None}
    roster = await Roster.make(session, user, company, employee=f_skatt, avgifter_amount_override=5000, override_reason="Rättat")
    assert (await roster.calculate()).ok
    assert matches(await roster.totals(), {"total_gross": 15000, "total_avgifter": 0, "total_employer_cost": 15000})


class TestForhojtSkatteavdrag:
  """Förhöjt skatteavdrag (SFL 11 kap. 22 §)."""

  async def test_passes_the_employees_request_to_the_engine_and_freezes_the_extra_on_the_row(
    self, session: AsyncSession, user: User, company: UUID, engine: Any
  ) -> None:
    calls = engine(taxWithheld=11772, extraTaxWithheld=6555, netSalary=18228)
    roster = await Roster.make(session, user, company, employee={"extra_tax_percentage": 45})
    assert (await roster.calculate()).ok
    assert matches(calls[0], {"extraTaxAmount": None, "extraTaxPercentage": 45})
    assert matches(await roster.payslip(), {"tax_withheld": 11772, "extra_tax_withheld": 6555})
    assert matches(await roster.totals(), {"total_tax": 11772, "total_net": 18228})

  async def test_reads_an_employee_row_without_a_request_as_no_request(self, session: AsyncSession, user: User, company: UUID, engine: Any) -> None:
    calls = engine(extraTaxWithheld=0)
    roster = await Roster.make(session, user, company)
    await roster.calculate()
    assert matches(calls[0], {"extraTaxAmount": None, "extraTaxPercentage": None})
    assert matches(await roster.payslip(), {"extra_tax_withheld": 0})


class TestAStaleSalaryTypeSnapshot:
  """Agent feedback seq 869949."""

  async def test_swaps_the_base_line_and_the_snapshot_for_an_employee_now_paid_monthly_then_prices_the_new_line(
    self, session: AsyncSession, user: User, company: UUID, engine: Any
  ) -> None:
    calls = engine()
    roster = await Roster.make(session, user, company, salary_type="hourly")
    await roster.base_line("hourly_salary", 0)
    assert (await roster.calculate()).ok
    # New Grundlön first, then the stale Timlön goes, then the snapshot, then the monthly branch prices the new line;
    # the calculated row last.
    assert roster.writes[:4] == ["salary_line_items.insert", "salary_line_items.delete", "salary_run_employees.update", "salary_line_items.update"]
    assert roster.writes[-1] == "salary_run_employees.update"
    assert await roster.base_lines() == [("monthly_salary", "Grundlön", 30000)]
    # The engine priced the live pay type, and the row write keeps the snapshot in line with it.
    assert matches(calls[0], {"salaryType": "monthly", "monthlySalary": 30000})
    assert matches(await roster.payslip(), {"salary_type": "monthly", "monthly_salary": 30000})

  async def test_prices_an_employee_now_paid_monthly_at_the_employees_monthly_salary_not_the_hourly_rows_0_kr(
    self, session: AsyncSession, user: User, company: UUID, engine: Any
  ) -> None:
    # crm#1337. Joined the run as hourly: the row never had a monthly salary of its own.
    calls = engine()
    roster = await Roster.make(session, user, company, salary_type="hourly", monthly_salary=0)
    await roster.base_line("hourly_salary", 0)
    assert (await roster.calculate()).ok
    assert matches(calls[0], {"salaryType": "monthly", "monthlySalary": 30000})
    assert matches(await roster.payslip(), {"salary_type": "monthly", "monthly_salary": 30000})
    assert await roster.base_lines() == [("monthly_salary", "Grundlön", 30000)]

  async def test_clears_the_monthly_salary_of_an_employee_now_paid_hourly(self, session: AsyncSession, user: User, company: UUID, engine: Any) -> None:
    # crm#1337
    calls = engine()
    roster = await Roster.make(session, user, company, employee={"salary_type": "hourly", "hourly_rate": 185}, hours_worked=10)
    await roster.base_line("monthly_salary", 30000)
    assert (await roster.calculate()).ok
    assert matches(await roster.payslip(), {"salary_type": "hourly", "monthly_salary": 0})
    assert matches(calls[0], {"salaryType": "hourly", "monthlySalary": 0})

  async def test_keeps_a_monthly_salary_set_in_the_run_when_the_pay_type_is_unchanged(
    self, session: AsyncSession, user: User, company: UUID, engine: Any
  ) -> None:
    # 25 000 typed in the run; the employee's own salary is 30 000.
    calls = engine()
    roster = await Roster.make(session, user, company, monthly_salary=25000)
    assert (await roster.calculate()).ok
    assert matches(calls[0], {"salaryType": "monthly", "monthlySalary": 25000})
    assert (await roster.payslip())["monthly_salary"] == 25000

  async def test_leaves_the_base_line_alone_when_the_snapshot_matches_the_employee(self, session: AsyncSession, user: User, company: UUID, engine: Any) -> None:
    engine()
    roster = await Roster.make(session, user, company)
    assert (await roster.calculate()).ok
    assert "salary_line_items.insert" not in roster.writes
    assert roster.writes.count("salary_run_employees.update") == 1  # the row write only


class TestAPersonnummerThatCannotBeRead:
  async def test_leaves_the_row_without_a_calculation_and_warns_so_approval_and_booking_refuse_the_run(
    self, session: AsyncSession, user: User, company: UUID, engine: Any
  ) -> None:
    # An earlier calculation's proof is cleared too, not left standing.
    engine(steps=STEPS)
    roster = await Roster.make(session, user, company)
    assert (await roster.calculate()).ok
    assert (await roster.payslip())["calculation_breakdown"] is not None

    engine(personnummerUnreadable=True, steps=STEPS)
    result = await roster.calculate()
    assert result.ok
    assert "Personnumret kunde inte läsas för Test Testsson" in result.warnings[0]
    assert "Beräkna om lönekörningen" in result.warnings[0]
    stored = await roster.payslip()
    assert stored["calculation_breakdown"] is None

    # The rule review, approval, booking and the AGI share reads it as uncalculated.
    stored["employee"] = await row(session, "employees", stored["employee_id"])
    run = await roster.totals()
    assert run["status"] == "draft"
    assert run_calculation_state(run, [stored]) == "stale"
    verdict = validate_run_for_approval([stored], run)
    assert verdict.uncalculated == ["Test Testsson"]
    assert len(verdict.blocking) == 1

  async def test_records_the_calculation_and_adds_no_such_warning_when_the_personnummer_is_read(
    self, session: AsyncSession, user: User, company: UUID, engine: Any
  ) -> None:
    engine(personnummerUnreadable=False, steps=STEPS)
    roster = await Roster.make(session, user, company)
    result = await roster.calculate()
    assert result.ok
    assert not any("Personnumret" in warning for warning in result.warnings)
    assert (await roster.payslip())["calculation_breakdown"] == {"steps": STEPS}
