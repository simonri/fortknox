"""Port of src/lib/salary/__tests__/line-item-roles.test.ts (16 cases): every payslip line type has a role, and every
role is paid (crm#1331).

An hourly_salary row on a monthly-paid payslip was accepted, stored and printed, but no step of the calculation read
it. These tests pin the role map against the API schema and the database CHECK, run each accepted type through the
engine to prove some step consumes it, and cover the base-salary pair end to end: engine, run calculation and line
commands. The TS read the CHECK out of its migrations and queued the Supabase reads; here the constraint and the rows
are the database's own."""

import re
from typing import Any, get_args
from uuid import UUID

import pytest
from api.common.api_schemas.salary import SalaryLineItemTypeSchema
from api.models.user import User
from api.salary import payslip_lines
from api.salary.account_mapping import TAX_FREE_REIMBURSEMENT_TYPES
from api.salary.benefit_payments import BENEFIT_ITEM_TYPES
from api.salary.calculation_engine import calculate_salary
from api.salary.line_item_roles import PAYSLIP_LINE_ROLES, is_base_salary_display_line, line_types_with_role
from api.salary.payslip_lines import (
  OWN_HOURLY_SALARY_LINE_MESSAGE,
  OWN_MONTHLY_SALARY_LINE_MESSAGE,
  create_payslip_line,
  update_payslip_line,
)
from api.tests.salary.conftest import count, insert_employee, insert_line_item, insert_run, insert_run_employee, row
from api.tests.salary.engine_support import CONFIG_2026, mock_personnummer
from api.tests.salary.payroll_fixtures import PayrollDb, Row, draft_run, employee, hourly_line, line, payroll_db, roster_row, worked
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["payroll_db"]

API_TYPES: tuple[str, ...] = get_args(SalaryLineItemTypeSchema.__value__)
# Words only, and the engine's own rounding output (the API refuses it).
PAID_TYPES = [t for t in API_TYPES if PAYSLIP_LINE_ROLES[t] not in ("text", "net_rounding")]


class TestPayslipLineRoles:
  @pytest.mark.asyncio
  async def test_names_every_type_the_database_accepts_and_nothing_else(self, session: AsyncSession) -> None:
    definition = (
      await session.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'salary_line_items_item_type_check'"))
    ).scalar_one()
    assert sorted(PAYSLIP_LINE_ROLES) == sorted(re.findall(r"'([a-z0-9_]+)'", definition))

  def test_names_every_type_the_api_accepts(self) -> None:
    assert [t for t in API_TYPES if t not in PAYSLIP_LINE_ROLES] == []
    assert len(API_TYPES) > 0

  def test_agrees_with_the_reimbursement_and_benefit_lists_the_engine_reads(self) -> None:
    assert sorted(line_types_with_role("reimbursement")) == sorted(TAX_FREE_REIMBURSEMENT_TYPES)
    assert sorted(line_types_with_role("benefit")) == sorted(BENEFIT_ITEM_TYPES)


def engine_line(item_type: str, amount: float, **flags: bool) -> Row:
  wage = {"isTaxable": True, "isAvgiftBasis": True, "isVacationBasis": True, "isGrossDeduction": False, "isNetDeduction": False}
  return {"itemType": item_type, "amount": amount, **wage, **flags}


def typical_line(item_type: str) -> Row:
  """A line of the type with the flags and sign its role is entered with."""
  match PAYSLIP_LINE_ROLES[item_type]:
    case "gross_deduction":
      return engine_line(item_type, -1000, isVacationBasis=False, isGrossDeduction=True)
    case "net_deduction":
      return engine_line(item_type, -1000, isTaxable=False, isAvgiftBasis=False, isVacationBasis=False, isNetDeduction=True)
    case "reimbursement":
      return engine_line(item_type, 1000, isTaxable=False, isAvgiftBasis=False, isVacationBasis=False)
    case "benefit":
      return engine_line(item_type, 1000, isVacationBasis=False)
    case "absence":
      return engine_line(item_type, -1000, isVacationBasis=False)
    case _:
      return engine_line(item_type, 1000)


def calculate(line_items: list[Row], **overrides: Any) -> Row:
  input_ = {
    "employmentType": "employee",
    "salaryType": "monthly",
    "monthlySalary": 30000,
    "employmentDegree": 100,
    "taxTableNumber": None,
    "taxColumn": 1,
    "isSidoinkomst": False,
    "jamkningPercentage": None,
    "jamkningValidFrom": None,
    "jamkningValidTo": None,
    "fSkattStatus": "a_skatt",
    "personnummer": "encrypted",
    "paymentDate": "2026-10-25",
    "vacationRule": "procentregeln",
    "vacationDaysPerYear": 25,
    "semestertillaggRate": 0.0043,
    "vaxaStodEligible": False,
    "vaxaStodStart": None,
    "vaxaStodEnd": None,
    "lineItems": line_items,
    **overrides,
  }
  return calculate_salary(input_, CONFIG_2026, [])


@pytest.fixture
def mocked_personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  mock_personnummer(monkeypatch)


@pytest.mark.usefixtures("mocked_personnummer")
class TestEveryAcceptedLineTypeIsPaid:
  @pytest.mark.parametrize("item_type", PAID_TYPES)
  def test_changes_the_pay_when_added(self, item_type: str) -> None:
    # A base-salary type is pay on the payslip whose base it is not.
    salary_type = "hourly" if item_type == "monthly_salary" else "monthly"

    def pay_figures(lines: list[Row]) -> list[float]:
      result = calculate(lines, salaryType=salary_type, hourlyRate=200, hoursWorked=150)
      return [result[key] for key in ("grossSalary", "taxableIncome", "netSalary", "avgifterBasis")]

    assert pay_figures([typical_line(item_type)]) != pay_figures([])


def timlon(amount: float) -> Row:
  return engine_line("hourly_salary", amount)


def grundlon(amount: float) -> Row:
  return engine_line("monthly_salary", amount)


@pytest.mark.usefixtures("mocked_personnummer")
class TestCalculateSalaryBaseSalaryRows:
  def test_pays_extra_hours_at_timlon_on_a_monthly_payslip_as_wages(self) -> None:
    # 10 h x 250 kr on top of 30 000 kr, next to the Grundlön display row.
    result = calculate([grundlon(30000), timlon(2500)])
    assert (result["grossSalary"], result["taxableIncome"], result["avgifterBasis"]) == (32500, 32500, 32500)
    # Semestergrundande: 12 % of 32 500.
    assert result["vacationAccrual"] == 3900

  def test_reads_the_row_like_an_ovrigt_row_with_the_same_flags(self) -> None:
    as_timlon = calculate([timlon(2500)])
    as_other = calculate([engine_line("other", 2500)])
    for key in ("grossSalary", "vacationAccrual", "netSalary"):
      assert as_timlon[key] == as_other[key]

  def test_earns_semesterlon_as_variable_pay_under_sammaloneregeln(self) -> None:
    result = calculate([grundlon(30000), timlon(2500)], vacationRule="sammaloneregeln")
    # Tillägg 30 000 x 0,43 % x 25/12 = 268,75, plus 12 % of the 2 500.
    assert result["vacationAccrual"] == 568.75

  def test_never_counts_the_payslips_own_row(self) -> None:
    hourly = calculate([timlon(30000)], salaryType="hourly", hourlyRate=200, hoursWorked=150)
    assert (hourly["grossSalary"], hourly["vacationAccrual"]) == (30000, 3600)
    monthly = calculate([grundlon(30000)])
    assert (monthly["grossSalary"], monthly["vacationAccrual"]) == (30000, 3600)


class TestIsBaseSalaryDisplayLine:
  def test_is_the_base_type_of_a_given_pay_type_and_every_base_type_when_none_is_known(self) -> None:
    assert is_base_salary_display_line("monthly_salary", ["monthly"]) is True
    assert is_base_salary_display_line("hourly_salary", ["monthly"]) is False
    assert is_base_salary_display_line("hourly_salary", ["monthly", "hourly"]) is True
    assert is_base_salary_display_line("hourly_salary", [None, None]) is True
    assert is_base_salary_display_line("bonus", []) is False


RUN = "run-2026-10"
EMP = "emp-1331"
SRE = f"sre-{RUN}-{EMP}"


def seed(emp: Row, line_items: list[Row], *, roster: Row | None = None, worked_days: list[Row] | None = None) -> dict[str, list[Row]]:
  return {
    "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}}],
    "salary_runs": [draft_run(RUN, 2026, 10, "2026-10-25")],
    "employees": [emp],
    "salary_run_employees": [roster_row(RUN, emp, **(roster or {}))],
    "salary_line_items": line_items,
    "salary_worked_days": worked_days or [],
  }


@pytest.mark.asyncio
class TestRunSalaryCalculationBaseSalaryRows:
  async def test_pays_a_hand_added_timlon_row_on_a_monthly_payslip_and_keeps_it_across_recalculations(self, payroll_db: PayrollDb) -> None:
    extra_hours = line(SRE, "li-1", "hourly_salary", "Extra timmar", 2500, quantity=10, unit_price=250, sort_order=5)
    await payroll_db.seed(seed(employee(EMP), [line(SRE, "li-0", "monthly_salary", "Grundlön", 30000), extra_hours]))
    assert (await payroll_db.calculate(RUN)).ok
    paid = await payroll_db.one("salary_run_employees", SRE)
    assert (paid["gross_salary"], paid["vacation_accrual"]) == (32500, 3900)
    assert (await payroll_db.calculate(RUN)).ok
    assert (await payroll_db.one("salary_run_employees", SRE))["gross_salary"] == 32500
    assert len(hourly_line(await payroll_db.lines(SRE))) == 1

  async def test_pays_an_hourly_payslip_its_worked_hours_once_whatever_its_timlon_row_says(self, payroll_db: PayrollDb) -> None:
    hourly = employee(EMP, salary_type="hourly", hourly_rate=200, monthly_salary=None)
    days = worked(EMP, [(f"2026-10-0{day}", 8) for day in (1, 2, 5, 6, 7)])
    await payroll_db.seed(seed(hourly, [line(SRE, "li-0", "hourly_salary", "Timlön", 6000)], worked_days=days))
    assert (await payroll_db.calculate(RUN)).ok
    # 40 h x 200 kr, the Timlön row rewritten to it rather than added.
    assert (await payroll_db.one("salary_run_employees", SRE))["gross_salary"] == 8000
    assert [li["amount"] for li in hourly_line(await payroll_db.lines(SRE))] == [8000]

  async def test_does_not_pay_the_timlon_row_of_a_snapshot_the_employee_has_left_for_monthly_pay(self, payroll_db: PayrollDb) -> None:
    # The run row still says hourly; the employee is monthly now. The old Timlön row is the display the calculation
    # swaps for a Grundlön row.
    old_line = line(SRE, "li-0", "hourly_salary", "Timlön", 6000)
    await payroll_db.seed(seed(employee(EMP), [old_line], roster={"salary_type": "hourly", "monthly_salary": 30000}))
    assert (await payroll_db.calculate(RUN)).ok
    assert (await payroll_db.one("salary_run_employees", SRE))["gross_salary"] == 30000
    assert [li["item_type"] for li in await payroll_db.lines(SRE)] == ["monthly_salary"]


HOURS_INPUT: Row = {
  "item_type": "hourly_salary",
  "description": "Extra timmar",
  "quantity": 10,
  "unit_price": 250,
  "amount": 2500,
  "is_taxable": True,
  "is_avgift_basis": True,
  "is_vacation_basis": True,
  "is_gross_deduction": False,
  "is_net_deduction": False,
  "sort_order": 0,
}


class Payslips:
  """Payslips in draft runs of their own, by the run's snapshot of the pay type and the employee's current one."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self._month = 0

  async def add(self, *, snapshot: str, current: str) -> tuple[UUID, UUID, UUID]:
    self._month += 1
    run_id = await insert_run(self.session, self.company, self.user.id, period_month=self._month)
    pay = {"hourly_rate": 200} if current == "hourly" else {"monthly_salary": 30000}
    employee_id = await insert_employee(self.session, self.company, self.user.id, personnummer=f"19020304000{self._month}", salary_type=current, **pay)
    return run_id, employee_id, await insert_run_employee(self.session, self.company, run_id, employee_id, salary_type=snapshot)

  async def create(self, item_type: str, *, snapshot: str, current: str) -> tuple[Row, int]:
    """The command's answer and how many lines the payslip has after it."""
    run_id, employee_id, sre_id = await self.add(snapshot=snapshot, current=current)
    result = await create_payslip_line(
      self.session,
      company_id=self.company,
      salary_run_id=str(run_id),
      target={"employeeId": str(employee_id)},
      body={**HOURS_INPUT, "item_type": item_type},
    )
    return result, await count(self.session, "SELECT count(*) FROM salary_line_items WHERE salary_run_employee_id = :s", s=sre_id)


@pytest.fixture
def payslips(session: AsyncSession, company: UUID, user: User) -> Payslips:
  return Payslips(session, company, user)


@pytest.mark.asyncio
class TestPayslipLineCommandsBaseSalaryRows:
  async def test_adds_extra_hours_at_timlon_to_a_monthly_payslip(self, payslips: Payslips) -> None:
    result, stored = await payslips.create("hourly_salary", snapshot="monthly", current="monthly")
    assert (result["ok"], stored) == (True, 1)
    saved = await row(payslips.session, "salary_line_items", result["data"]["id"])
    assert (saved["item_type"], saved["amount"], saved["quantity"]) == ("hourly_salary", 2500, 10)

  async def test_refuses_a_timlon_row_on_an_hourly_payslip(self, payslips: Payslips) -> None:
    result, stored = await payslips.create("hourly_salary", snapshot="hourly", current="hourly")
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "item_type", "message": OWN_HOURLY_SALARY_LINE_MESSAGE}}
    assert stored == 0

  async def test_refuses_a_grundlon_row_on_a_monthly_payslip_and_on_a_payslip_moving_to_monthly_pay(self, payslips: Payslips) -> None:
    result, stored = await payslips.create("monthly_salary", snapshot="monthly", current="monthly")
    assert (result["ok"], result["details"]["message"], stored) == (False, OWN_MONTHLY_SALARY_LINE_MESSAGE, 0)
    result, stored = await payslips.create("hourly_salary", snapshot="monthly", current="hourly")
    assert (result["ok"], result["details"]["field"], stored) == (False, "item_type", 0)

  async def test_reads_no_pay_type_for_any_other_line(self, payslips: Payslips, monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[str] = []
    attempt = payslip_lines.attempt

    async def recorded(session: AsyncSession, sql: str, *args: Any, **kwargs: Any) -> Any:
      reads.append(sql)
      return await attempt(session, sql, *args, **kwargs)

    monkeypatch.setattr(payslip_lines, "attempt", recorded)
    result, stored = await payslips.create("other", snapshot="hourly", current="hourly")
    assert (result["ok"], stored) == (True, 1)
    assert not any("salary_type" in sql for sql in reads)
    await payslips.create("hourly_salary", snapshot="hourly", current="hourly")
    assert any("salary_type" in sql for sql in reads)

  async def test_refuses_retyping_a_line_into_the_payslips_own_timlon(self, payslips: Payslips) -> None:
    run_id, _, sre_id = await payslips.add(snapshot="hourly", current="hourly")
    line_id = await insert_line_item(payslips.session, payslips.company, sre_id, **{**HOURS_INPUT, "item_type": "other"})
    result = await update_payslip_line(
      payslips.session, company_id=payslips.company, salary_run_id=str(run_id), line_id=str(line_id), patch={"item_type": "hourly_salary"}
    )
    assert (result["ok"], result["code"], result["details"]["field"]) == (False, "VALIDATION_ERROR", "item_type")
    assert (await row(payslips.session, "salary_line_items", line_id))["item_type"] == "other"
