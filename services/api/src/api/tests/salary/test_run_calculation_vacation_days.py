"""Port of src/lib/salary/__tests__/run-calculation-vacation-days.test.ts (13 cases): vacation days taken (a manual
item_type 'vacation' line, quantity = days) through the real calculation, on real rows (crm#1331, issue #85).

Semesterlagen (1977:480):
- 16 a §: under sammalöneregeln the monthly salary runs on and every paid day earns a semestertillägg, 0,43 % of the
  månadslön by law (a kollektivavtal may raise it: employees.semestertillagg_rate).
- 16 b §: under procentregeln the semesterlön is 12 % of the pay of the intjänandeår, per paid day that total over the
  days earned (7 §); the salary for the days goes.
- 8 §: obetalda dagar carry no semesterlön: one dagslön off per day.

A vacation line without an amount is priced by the calculation; a line with an amount is paid as entered. The derived
rows carry calculation_source 'vacation_pay' and are replaced on every calculation."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import pytest
from api.salary.run_calculation import RunSalaryCalculationResult
from api.tests.salary.payroll_fixtures import PayrollDb, Row, draft_run, employee, line, new_payroll, payroll_db, roster_row

__all__ = ["new_payroll", "payroll_db"]

pytestmark = pytest.mark.asyncio

RUN = "run-vacation-2026-07"
EMP = "emp-vera"
SRE = f"sre-{RUN}-{EMP}"
MONTHLY = 40000


def booked_history(start: str, count: int, basis: int = MONTHLY) -> dict[str, list[Row]]:
  """Booked payslips paid on the 25th from `start` (YYYY-MM) for `count` months, each calculated under procentregeln on
  a semesterunderlag of `basis`: the breakdown step the base is read from."""
  runs: list[Row] = []
  roster: list[Row] = []
  year, month = int(start[:4]), int(start[5:7])
  for _ in range(count):
    period = f"{year}-{month:02d}"
    run_id = f"run-history-{period}"
    runs.append(draft_run(run_id, year, month, f"{period}-25", status="booked"))
    steps = [
      {"label": "Grundlön", "formula": "", "input": {}, "output": MONTHLY},
      {
        "label": "Semesteravsättning (procentregeln 12 %)",
        "formula": "semesterunderlag × 12 %",
        "input": {"vacation_basis": basis, "rate": 0.12},
        "output": basis * 0.12,
      },
    ]
    roster.append(roster_row(run_id, employee(EMP, monthly_salary=MONTHLY), gross_salary=MONTHLY, calculation_breakdown={"steps": steps}))
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
  return {"runs": runs, "roster": roster}


def vacation_line(line_id: str, quantity: float, **fields: Any) -> Row:
  """The row "Lägg till rad" gives for vacation days."""
  return line(
    SRE,
    line_id,
    "vacation",
    fields.pop("description", "Semester"),
    fields.pop("amount", 0),
    **{"quantity": quantity, "is_vacation_basis": False, "vacation_category": "paid", "sort_order": 30, **fields},
  )


# Five days off in July, the days alone.
DAYS_ONLY = vacation_line("li-vacation", 5)
# The same days with the semestertillägg typed on the line: 5 x 0,43 % x 40 000 kr.
WITH_TILLAGG = {**DAYS_ONLY, "description": "Semestertillägg 5 dagar", "unit_price": 172, "amount": 860}


@dataclass
class Outcome:
  result: RunSalaryCalculationResult
  sre: Row
  derived: list[Row]

  @property
  def steps(self) -> list[Row]:
    steps: list[Row] = self.sre["calculation_breakdown"]["steps"]
    return steps

  def step(self, label_start: str) -> Row:
    return next(s for s in self.steps if s["label"].startswith(label_start))


async def derived_lines(db: PayrollDb) -> list[Row]:
  return [li for li in await db.lines(SRE) if li["calculation_source"] == "vacation_pay"]


async def run(
  db: PayrollDb,
  rule: Literal["sammaloneregeln", "procentregeln"],
  *vacation_lines: Row,
  basis: Literal["calendar", "statutory_apr_mar"] = "statutory_apr_mar",
  history: dict[str, list[Row]] | None = None,
  run_status: str = "draft",
  **employee_fields: Any,
) -> Outcome:
  vera = employee(EMP, first_name="Vera", **{"monthly_salary": MONTHLY, "vacation_rule": rule, **employee_fields})
  history = history or {"runs": [], "roster": []}
  await db.seed(
    {
      "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}, "salary_vacation_year_basis": basis}],
      "salary_runs": [draft_run(RUN, 2026, 7, "2026-07-25", status=run_status), *history["runs"]],
      "employees": [vera],
      "salary_run_employees": [roster_row(RUN, vera), *history["roster"]],
      "salary_line_items": [line(SRE, "li-base", "monthly_salary", "Grundlön", vera["monthly_salary"]), *vacation_lines],
    }
  )
  result = await db.calculate(RUN)
  return Outcome(result, await db.one("salary_run_employees", SRE), await derived_lines(db))


async def calculate(db: PayrollDb, rule: Literal["sammaloneregeln", "procentregeln"], *vacation_lines: Row, **options: Any) -> Outcome:
  out = await run(db, rule, *vacation_lines, **options)
  assert out.result.ok, out.result.details
  return out


def assert_has(row: Row, expected: Row) -> None:
  assert {key: row[key] for key in expected} == expected


class TestSammaloneregeln:
  async def test_5_paid_days_derive_a_semestertillagg_of_860_kr_on_top_of_the_running_salary(
    self, payroll_db: PayrollDb, new_payroll: Callable[[], Awaitable[PayrollDb]]
  ) -> None:
    plain = (await calculate(await new_payroll(), "sammaloneregeln")).sre
    out = await calculate(payroll_db, "sammaloneregeln", DAYS_ONLY)

    [derived] = out.derived
    assert_has(
      derived,
      {
        "salary_run_employee_id": SRE,
        "item_type": "vacation",
        "calculation_source": "vacation_pay",
        "description": "Semestertillägg 5 dagar × 172,00 kr (0,43 % av 40 000,00 kr)",
        "quantity": None,
        "amount": 860,
        "is_taxable": True,
        "is_avgift_basis": True,
        "is_vacation_basis": False,
        "is_gross_deduction": False,
        "account_number": None,
      },
    )
    # Månadslön unchanged (16 a §), the tillägg on top: taxed and in the avgiftsunderlag.
    assert out.sre["gross_salary"] == MONTHLY + 860
    assert out.sre["avgifter_basis"] == MONTHLY + 860
    assert out.sre["tax_withheld"] > plain["tax_withheld"]
    # The days stay on the operator's line for the ledger; the derived row carries none.
    assert out.sre["vacation_days_taken"] == 5
    assert_has(next(li for li in await payroll_db.lines(SRE) if li["id"] == "li-vacation"), DAYS_ONLY)
    # Semesteravsättning 40 000 x 0,43 % x 25 / 12 = 358,33, as without days: the tillägg is no wage addition.
    assert out.sre["vacation_accrual"] == plain["vacation_accrual"] == 358.33
    # Every input is on the breakdown, before Bruttolön.
    labels = [s["label"] for s in out.steps]
    assert labels.index("Semestertillägg (Semesterlagen 16 a §, 0,43 %)") < labels.index("Bruttolön")
    assert_has(out.step("Semestertillägg")["input"], {"paid_days": 5, "monthly_salary": 40000, "semestertillagg_rate": 0.0043, "per_day": 172})
    assert any("Semesterlön för uttagna semesterdagar har räknats fram för Vera Testsson" in w for w in out.result.warnings)

  async def test_a_second_calculation_replaces_the_derived_row_instead_of_adding_one(self, payroll_db: PayrollDb) -> None:
    await calculate(payroll_db, "sammaloneregeln", DAYS_ONLY)
    assert (await payroll_db.calculate(RUN)).ok
    assert [li["amount"] for li in await derived_lines(payroll_db)] == [860]
    assert (await payroll_db.one("salary_run_employees", SRE))["gross_salary"] == MONTHLY + 860

  async def test_a_line_with_an_amount_is_paid_as_entered_and_derives_nothing(self, payroll_db: PayrollDb) -> None:
    out = await calculate(payroll_db, "sammaloneregeln", WITH_TILLAGG)
    assert out.derived == []
    assert (out.sre["gross_salary"], out.sre["vacation_days_taken"]) == (MONTHLY + 860, 5)

  async def test_sparade_dagar_at_a_kollektivavtal_rate_of_0_8_percent(self, payroll_db: PayrollDb) -> None:
    """3 days x 0,8 % x 40 000 = 960 kr (22 §)."""
    saved = vacation_line("li-saved", 3, vacation_category="saved", vacation_saved_year="2024")
    out = await calculate(payroll_db, "sammaloneregeln", saved, semestertillagg_rate=0.008)
    assert [li["amount"] for li in out.derived] == [960]
    assert out.sre["gross_salary"] == MONTHLY + 960

  async def test_part_time_at_four_days_a_week_pays_5_days_for_4_off(self, payroll_db: PayrollDb) -> None:
    """60 % of 30 000 = 18 000 kr, 4 days off = 5 paid days x 77,40 = 387 kr (12 a §)."""
    part_time = {"monthly_salary": 30000, "employment_degree": 60, "workdays_per_week": 4, "hours_per_week": 24}
    out = await calculate(payroll_db, "sammaloneregeln", vacation_line("li-vacation", 4), **part_time)
    [derived] = out.derived
    assert_has(derived, {"description": "Semestertillägg 5 betalda dagar (4 lediga) × 77,40 kr (0,43 % av 18 000,00 kr)", "amount": 387})
    assert (out.sre["gross_salary"], out.sre["vacation_paid_days_per_day_off"]) == (18000 + 387, 1.25)

  async def test_obetalda_dagar_take_one_dagslon_each_off_the_salary(self, payroll_db: PayrollDb) -> None:
    """2 x 40 000 / 21 = 2 x 1 904,76 = -3 809,52 kr."""
    out = await calculate(payroll_db, "sammaloneregeln", vacation_line("li-unpaid", 2, vacation_category="unpaid"))
    [derived] = out.derived
    assert_has(derived, {"description": "Obetald semester 2 dagar × 1 904,76 kr", "amount": -3809.52, "is_vacation_basis": True, "is_gross_deduction": True})
    assert out.sre["gross_salary"] == 36190.48

  async def test_forskott_derives_nothing_the_salary_runs_on_and_the_breakdown_says_why(self, payroll_db: PayrollDb) -> None:
    out = await calculate(payroll_db, "sammaloneregeln", vacation_line("li-advance", 2, vacation_category="advance"))
    assert out.derived == []
    assert out.sre["gross_salary"] == MONTHLY
    step = out.step("Förskottssemester")
    assert (step["label"], step["output"]) == ("Förskottssemester", None)


class TestProcentregeln:
  async def test_with_the_intjanandear_in_fortknox_an_avdrag_and_the_semesterlon(self, payroll_db: PayrollDb) -> None:
    """Avdrag 5 x 1 904,76, semesterlön 5 x 12 % x 480 000 / 25 = 11 520 kr."""
    out = await calculate(payroll_db, "procentregeln", DAYS_ONLY, history=booked_history("2025-04", 12))
    assert [(li["description"], li["amount"], li["is_vacation_basis"], li["is_gross_deduction"]) for li in out.derived] == [
      ("Semesterlöneavdrag 5 dagar × 1 904,76 kr", -9523.8, True, True),
      ("Semesterlön 5 dagar × 2 304,00 kr (12 % av 480 000,00 kr / 25 dagar, 2025/2026)", 11520, False, False),
    ]
    # 40 000 - 9 523,80 + 11 520 = 41 996,20 kr.
    assert out.sre["gross_salary"] == 41996.2
    # The month accrues on worked pay only (16 b § andra stycket 1): 12 % x 30 476,20 = 3 657,14 kr.
    assert out.sre["vacation_accrual"] == 3657.14
    assert out.sre["vacation_days_taken"] == 5
    assert_has(out.step("Semesterlön (")["input"], {"vacation_basis": 480000, "earned_days": 25, "payslips": 12, "earning_year": "2025/2026"})

  async def test_calendar_basis_reads_the_previous_calendar_year(self, payroll_db: PayrollDb) -> None:
    """2025 in full, the same 2 304 kr a day."""
    out = await calculate(payroll_db, "procentregeln", DAYS_ONLY, basis="calendar", history=booked_history("2025-01", 12))
    assert out.sre["gross_salary"] == 41996.2

  async def test_without_the_base_year_the_run_is_refused_by_name_and_nothing_is_written(self, payroll_db: PayrollDb) -> None:
    out = await run(payroll_db, "procentregeln", DAYS_ONLY, history=booked_history("2026-01", 6))
    result = out.result
    assert (result.ok, result.code, result.details["reason"]) == (False, "SALARY_RUN_VACATION_PAY_UNDETERMINED", "vacation_pay_undetermined")
    [issue] = result.details["issues"]
    assert issue["employee"] == "Vera Testsson"
    assert "saknar godkända lönebesked för 9 månader mellan 2025-04 och 2025-12" in issue["message"]
    assert "no approved, paid or booked payslip" in issue["message_en"]
    assert (result.message_sv or "").startswith("Vera Testsson: semesterlönen enligt procentregeln är 12 %")
    assert out.derived == []
    assert (out.sre["gross_salary"], out.sre["calculation_breakdown"]) == (0, None)
    assert [li["id"] for li in await payroll_db.rows("salary_line_items")] == ["li-base", "li-vacation"]

  async def test_a_line_with_an_amount_needs_no_base_the_operator_priced_it(self, payroll_db: PayrollDb) -> None:
    out = await calculate(payroll_db, "procentregeln", {**DAYS_ONLY, "description": "Semesterlön 5 dagar", "amount": 2000})
    assert out.derived == []
    assert out.sre["gross_salary"] == MONTHLY + 2000

  async def test_obetalda_dagar_deduct_without_any_base_and_lower_the_months_base(self, payroll_db: PayrollDb) -> None:
    out = await calculate(payroll_db, "procentregeln", vacation_line("li-unpaid", 1, vacation_category="unpaid"))
    assert out.sre["gross_salary"] == 38095.24
    # Pay never earned lowers the base: 12 % x 38 095,24 = 4 571,43 kr.
    assert out.sre["vacation_accrual"] == 4571.43


async def test_a_booked_run_is_never_recalculated_its_stored_lines_and_figures_stay_as_booked(payroll_db: PayrollDb) -> None:
  out = await run(payroll_db, "sammaloneregeln", DAYS_ONLY, run_status="booked")
  result = out.result
  assert (result.ok, result.code, result.details) == (False, "SALARY_RUN_CALCULATE_FAILED", {"currentStatus": "booked", "reason": "not_draft"})
  assert out.derived == []
  assert [li["id"] for li in await payroll_db.rows("salary_line_items")] == ["li-base", "li-vacation"]
