"""Port of src/lib/salary/__tests__/run-calculation-hourly-total.test.ts (4 cases): an hourly employee's hours as one
total for the period (accounted#1).

The payslip takes the period's worked hours either per day in the calendar or as one total on the run row
(salary_run_employees.hours_worked, set through set_run_employee_salary). The calculation must not care which: the same
hours give the same pay, the same tax and the same Timlön line, so a company that keeps hours in its own sheet does not
have to split them over days."""

from collections.abc import Awaitable, Callable
from typing import Any, Literal

import pytest
from api.tests.salary.payroll_fixtures import PayrollDb, Row, draft_run, employee, hourly_line, line, new_payroll, payroll_db, roster_row, worked

__all__ = ["new_payroll", "payroll_db"]

pytestmark = pytest.mark.asyncio

RUN = "run-h-2026-09"
SRE = f"sre-{RUN}-emp-tim"

PAY_COLUMNS = (
  "hours_worked",
  "gross_salary",
  "taxable_income",
  "tax_withheld",
  "net_salary",
  "avgifter_amount",
  "avgifter_basis",
  "vacation_accrual",
  "vacation_accrual_avgifter",
)
LINE_COLUMNS = ("item_type", "description", "quantity", "unit_price", "amount", "account_number")


def scenario(mode: Literal["calendar", "total"], *, hourly_rate: float = 187.5) -> dict[str, list[Row]]:
  """26 hours in September: per day (20 + 6) or as one total on the run row."""
  tim = employee("emp-tim", first_name="Tim", salary_type="hourly", monthly_salary=0, hourly_rate=hourly_rate)
  total = mode == "total"
  return {
    "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}}],
    "salary_runs": [draft_run(RUN, 2026, 9, "2026-09-25")],
    "employees": [tim],
    "salary_run_employees": [roster_row(RUN, tim, **({"hours_worked": 26} if total else {}))],
    # The Timlön line as each path leaves it before a calculation: seeded empty when the employee joined the run, or
    # priced by the total.
    "salary_line_items": [
      line(SRE, "li-tim-base", "hourly_salary", "Timlön", 4875, quantity=26, unit_price=187.5)
      if total
      else line(SRE, "li-tim-base", "hourly_salary", "Timlön", 0)
    ],
    "salary_worked_days": [] if total else worked("emp-tim", [("2026-09-07", 20), ("2026-09-08", 6)]),
  }


async def payslip(db: PayrollDb, seed: dict[str, list[Row]]) -> tuple[Row, list[Row]]:
  await db.seed(seed)
  result = await db.calculate(RUN)
  assert result.ok, result.details
  sre = await db.one("salary_run_employees", SRE)
  return {column: sre[column] for column in PAY_COLUMNS}, [{column: li[column] for column in LINE_COLUMNS} for li in await db.lines(SRE)]


def timlon(quantity: float, unit_price: float, amount: float, account_number: str | None = None) -> Row:
  return {
    "item_type": "hourly_salary",
    "description": "Timlön",
    "quantity": quantity,
    "unit_price": unit_price,
    "amount": amount,
    "account_number": account_number,
  }


class TestRunSalaryCalculationHourlyHoursAsOneTotal:
  async def test_pays_the_total_on_the_run_row_exactly_as_the_same_hours_entered_per_day(
    self, payroll_db: PayrollDb, new_payroll: Callable[[], Awaitable[Any]]
  ) -> None:
    per_day = await payslip(payroll_db, scenario("calendar"))
    assert await payslip(await new_payroll(), scenario("total")) == per_day

    # 26 h x 187,50 kr = 4 875 kr, on one Timlön line with the total.
    pay, lines = per_day
    assert (pay["hours_worked"], pay["gross_salary"]) == (26, 4875)
    assert hourly_line(lines) == [timlon(26, 187.5, 4875)]

  async def test_reprices_the_timlon_line_from_the_total_at_the_current_timlon(self, payroll_db: PayrollDb) -> None:
    # The line was priced when the total was set; the timlön changed since.
    pay, lines = await payslip(payroll_db, scenario("total", hourly_rate=200))
    assert pay["gross_salary"] == 5200
    assert hourly_line(lines) == [timlon(26, 200, 5200)]

  async def test_keeps_an_account_chosen_on_the_timlon_line_when_it_reprices_it(self, payroll_db: PayrollDb) -> None:
    seed = scenario("total")
    seed["salary_line_items"][0]["account_number"] = "7011"
    _, lines = await payslip(payroll_db, seed)
    assert hourly_line(lines) == [timlon(26, 187.5, 4875, "7011")]

  async def test_lets_calendar_days_win_over_a_total_on_the_run_row(self, payroll_db: PayrollDb) -> None:
    # Both present (the total was set before days were entered): the calendar is the source, as
    # set_run_employee_salary promises.
    pay, lines = await payslip(payroll_db, {**scenario("total"), "salary_worked_days": worked("emp-tim", [("2026-09-07", 8)])})
    assert (pay["hours_worked"], pay["gross_salary"]) == (8, 1500)
    assert hourly_line(lines) == [timlon(8, 187.5, 1500)]
