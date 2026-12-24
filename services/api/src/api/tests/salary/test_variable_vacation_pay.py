"""Port of src/lib/salary/__tests__/variable-vacation-pay.test.ts (34 cases): semesterlön for rörliga lönedelar under
sammalöneregeln (Semesterlagen 16 a § tredje stycket, 26 § andra stycket, 29 §; issue #60 B).

The pure rules first (what counts as variable pay, which payslips earn and which settle it), then the run calculation on
real rows: the first run after the semesterår pays the variable part once, a final pay settles the running year, and an
employee without variable pay is calculated exactly as before."""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from api.money import round_ore_double
from api.salary.calculation_engine import ADDITION_ITEM_TYPES
from api.salary.run_calculation import RunSalaryCalculationResult
from api.salary.variable_vacation_pay import (
  VARIABLE_PAY_ITEM_TYPES,
  PaidWithSalaryIssue,
  PayslipVariableVacationPay,
  VariablePayRun,
  breakdown_is_sammaloneregeln,
  is_variable_pay_line,
  paid_with_salary_issue,
  payslip_variable_vacation_pay,
  settled_with_salary,
  summarize_payslip,
  unpaid_variable_vacation_pay_at_year_end,
  vacation_year_label,
  variable_vacation_paid_with_salary,
)
from api.tests.salary.payroll_fixtures import PayrollDb, Row, draft_run, employee, line, new_payroll, payroll_db, roster_row
from api.tests.salary.test_run_calculation_query_count import recorded

__all__ = ["new_payroll", "payroll_db"]

SAMMALONE_BREAKDOWN = {"steps": [{"label": "Semesteravsättning (sammalöneregeln, tillägg 0,43 %)", "output": 268.75}]}
PROCENT_BREAKDOWN = {"steps": [{"label": "Semesteravsättning (procentregeln 12 %)", "output": 3600}]}


def paid(payment_date: str, variable_pay: float = 0, **over: Any) -> VariablePayRun:
  """One of the employee's payslips: booked and under sammalöneregeln unless given."""
  given = {"salary_run_id": f"run-{payment_date}", "status": "booked", "sammaloneregeln": True, "payout": 0, **over}
  return VariablePayRun(payment_date=payment_date, variable_pay=variable_pay, **given)


def owed_on(payment_date: str, runs: list[VariablePayRun], **over: Any) -> PayslipVariableVacationPay:
  given = {"basis": "calendar", "rate": 0.12, "final_settlement": False, "this_run_variable_pay": 0, **over}
  return payslip_variable_vacation_pay(payment_date=payment_date, runs=runs, **given)


def stored(item_type: str, amount: float, **over: Any) -> Row:
  flags = {"is_taxable": True, "is_vacation_basis": True, "is_gross_deduction": False, "is_net_deduction": False}
  return {"item_type": item_type, "amount": amount, **flags, **over}


def summary(*lines: Row, breakdown: Any = SAMMALONE_BREAKDOWN, salary_type: str | None = None) -> VariablePayRun:
  return summarize_payslip(
    salary_run_id="r", payment_date="2026-01-25", status="booked", calculation_breakdown=breakdown, lines=lines, salary_type=salary_type
  )


class TestWhatCountsAsVariablePay:
  def test_is_the_engines_wage_additions_without_semesterersattning(self) -> None:
    assert sorted(VARIABLE_PAY_ITEM_TYPES) == sorted(t for t in ADDITION_ITEM_TYPES if t != "semesterersattning")

  def test_needs_the_semester_base_flag_and_a_taxable_non_deduction_addition(self) -> None:
    ob = {"itemType": "ob_night", "amount": 100, "isTaxable": True, "isVacationBasis": True, "isGrossDeduction": False, "isNetDeduction": False}
    assert is_variable_pay_line(ob) is True
    assert is_variable_pay_line({**ob, "isVacationBasis": False}) is False
    assert is_variable_pay_line({**ob, "isTaxable": False}) is False
    assert is_variable_pay_line({**ob, "itemType": "semesterersattning"}) is False
    assert is_variable_pay_line({**ob, "itemType": "sick_day2_14", "amount": -100, "isGrossDeduction": True}) is False

  def test_leaves_out_the_payslips_own_base_row_but_counts_extra_hours_at_timlon(self) -> None:
    """crm#1331."""
    lines = [stored("monthly_salary", 30000), stored("hourly_salary", 2000), stored("ob_night", 500)]
    # Monthly pay: Grundlön shows the fixed base, the Timlön row is mertid.
    assert summary(*lines, salary_type="monthly").variable_pay == 2500
    # Hourly pay: Timlön is the display, a Grundlön row would be pay on top.
    assert summary(*lines, salary_type="hourly").variable_pay == 30500
    # Pay type unknown: neither base-salary row counts.
    assert summary(*lines).variable_pay == 500

  def test_counts_a_payout_only_on_a_payslip_calculated_under_sammaloneregeln(self) -> None:
    payout = stored("semesterersattning", 900, is_vacation_basis=False, calculation_source="vacation_compensation")
    assert summary(payout).payout == 900
    # vacation_rule 'semesterersattning': the same provenance is that rule's own payout.
    assert summary(payout, breakdown={"steps": [{"label": "Semesteravsättning (semesterersättning betald direkt)"}]}).payout == 0

  def test_reads_the_rule_a_payslip_was_calculated_under_from_its_breakdown(self) -> None:
    assert breakdown_is_sammaloneregeln(SAMMALONE_BREAKDOWN) is True
    for other in (PROCENT_BREAKDOWN, None, {"steps": "nope"}):
      assert breakdown_is_sammaloneregeln(other) is False


class TestPayslipVariableVacationPay:
  HISTORY = (
    paid("2025-12-25", 9999),  # two years back: outside
    paid("2026-03-25", 5000),
    paid("2026-06-25", 2500),
    paid("2026-07-25", 1000, sammaloneregeln=False),  # procentregeln
    paid("2026-08-25", 4000, status="review"),  # not fallen due
    paid("2026-09-25", 3000, status="corrected"),  # superseded
  )

  def test_pays_12_percent_of_the_previous_semesterar_in_the_first_run_after_it(self) -> None:
    result = owed_on("2027-01-25", [*self.HISTORY], this_run_variable_pay=800)
    assert result.year_start == "2026-01-01"
    owed = result.owed
    assert (owed.variable_pay, owed.run_count, owed.owed, owed.already_paid, owed.unpaid) == (7500, 2, 900, 0, 900)

  @pytest.mark.parametrize("status", ["draft", "review", "approved", "booked"])
  def test_pays_nothing_more_once_an_earlier_payslip_paid_it_whatever_its_status(self, status: str) -> None:
    assert owed_on("2027-02-25", [*self.HISTORY, paid("2027-01-25", payout=900, status=status)]).owed.unpaid == 0

  def test_a_corrected_payslips_payout_does_not_count(self) -> None:
    """Its correction run pays again."""
    assert owed_on("2027-01-25", [*self.HISTORY, paid("2027-01-25", payout=900, status="corrected")]).owed.unpaid == 900

  def test_tops_up_when_variable_pay_of_the_year_was_approved_after_the_payout(self) -> None:
    late = [paid("2026-12-25", 1000), paid("2027-01-25", payout=900)]
    assert owed_on("2027-02-25", [*self.HISTORY, *late]).owed.unpaid == 120

  def test_pays_nothing_during_the_year_the_variable_pay_is_earned(self) -> None:
    this_year = [r for r in self.HISTORY if r.payment_date >= "2026-01-01"]
    assert owed_on("2026-10-25", this_year, this_run_variable_pay=500).owed.unpaid == 0

  def test_a_final_pay_settles_the_running_year_too_this_payslip_included(self) -> None:
    """29 §: 2025-12 (9999) + 2026's due sammalöne pay (7500) + this payslip (500), less 300 paid in 2026."""
    owed = owed_on("2026-10-25", [*self.HISTORY, paid("2026-01-25", payout=300)], final_settlement=True, this_run_variable_pay=500).owed
    assert (owed.variable_pay, owed.unpaid) == (17999, round_ore_double(17999 * 0.12 - 300))

  def test_follows_the_april_to_march_semesterar(self) -> None:
    runs = [paid("2026-03-25", 5000), paid("2026-04-25", 1000), paid("2027-03-25", 2000)]  # March 2026: the year before
    result = owed_on("2027-04-25", runs, basis="statutory_apr_mar")
    assert (result.year_start, result.owed.unpaid) == ("2026-04-01", 360)
    assert vacation_year_label("2026-04-01", "statutory_apr_mar") == "2026/2027"
    assert vacation_year_label("2026-01-01", "calendar") == "2026"


def unpaid_at_2026_end(*runs: VariablePayRun) -> float:
  return unpaid_variable_vacation_pay_at_year_end(closing_year_start="2026-01-01", rate=0.12, runs=runs).unpaid


class TestUnpaidAtYearEnd:
  def test_is_the_closing_years_variable_part_once_the_year_before_was_paid(self) -> None:
    after_the_year_end = paid("2027-01-25", payout=600)
    assert unpaid_at_2026_end(paid("2025-06-25", 3000), paid("2026-01-25", payout=360), paid("2026-05-25", 5000), after_the_year_end) == 600

  def test_is_nothing_after_a_final_pay_settled_the_year(self) -> None:
    assert unpaid_at_2026_end(paid("2026-05-25", 5000), paid("2026-06-25", payout=600)) == 0


class TestPaidWithTheSalaryUnderAKollektivavtal:
  def test_is_only_the_marked_rows_never_an_unmarked_one_or_the_engines_payout(self) -> None:
    lines = [
      {"itemType": "semesterersattning", "amount": 600, "settlesVariableVacationPay": True},
      {"itemType": "semesterersattning", "amount": 999},
      {"itemType": "bonus", "amount": 5000, "settlesVariableVacationPay": True},
    ]
    assert variable_vacation_paid_with_salary(lines) == 600
    marked = stored("semesterersattning", 600, is_vacation_basis=False, calculation_source=None, settles_variable_vacation_pay=True)

    def figures(row: Row, **over: Any) -> tuple[float, float, float]:
      slip = summary(row, **over)
      return slip.paid_with_salary, slip.payout, slip.variable_pay

    assert figures(marked) == (600, 0, 0)
    # A hand-entered semesterersättning row without the mark settles nothing.
    assert figures({**marked, "settles_variable_vacation_pay": False}) == (0, 0, 0)
    assert figures({k: v for k, v in marked.items() if k != "settles_variable_vacation_pay"}) == (0, 0, 0)
    # The engine's own row is the payout, never a payment with the salary.
    assert figures({**marked, "calculation_source": "vacation_compensation"}) == (0, 600, 0)
    # A payslip calculated under procentregeln settled nothing of this.
    assert figures(marked, breakdown=PROCENT_BREAKDOWN) == (0, 0, 0)

  def test_lowers_the_payout_after_the_semesterar(self) -> None:
    owed = owed_on("2027-01-25", [paid("2026-03-25", 5000, paid_with_salary=600), paid("2026-06-25", 2500, paid_with_salary=300)]).owed
    assert (owed.variable_pay, owed.owed, owed.paid_with_salary, owed.already_paid, owed.unpaid) == (7500, 900, 900, 900, 0)

  def test_a_payment_settles_its_own_payslips_variable_pay_and_nothing_else(self) -> None:
    # 12 % of 5 000 is 600: a larger payment settles 600, a negative one nothing.
    cases = [(600, 5000), (400, 5000), (900, 5000), (600, 0), (-600, 5000)]
    assert [settled_with_salary(payment, pay, 0.12) for payment, pay in cases] == [600, 400, 600, 0, 0]
    # A payment on a later payslip settles nothing of December's: the payout pays that in full.
    runs = [paid("2026-12-25", 5000), paid("2026-12-28", paid_with_salary=600)]
    owed = owed_on("2027-01-25", runs, this_run_paid_with_salary=600).owed
    assert (owed.owed, owed.paid_with_salary, owed.unpaid) == (600, 0, 600)

  def test_refuses_a_payment_it_would_pay_again_and_the_mark_outside_sammaloneregeln(self) -> None:
    def issue(*amounts: float, mark: bool = True, rule: str = "sammaloneregeln", pay: float = 5000) -> PaidWithSalaryIssue | None:
      lines = [{"itemType": "semesterersattning", "amount": a, **({"settlesVariableVacationPay": True} if mark else {})} for a in amounts]
      return paid_with_salary_issue(vacation_rule=rule, lines=lines, variable_pay=pay, rate=0.12)

    assert issue(600) is None
    assert issue(900, mark=False) is None
    assert issue(600, 0.01) == PaidWithSalaryIssue("above_own", paid=600.01, own=600)
    # Last month's variable pay, paid on this payslip.
    assert issue(600, pay=0) == PaidWithSalaryIssue("above_own", paid=600, own=0)
    assert issue(-600) == PaidWithSalaryIssue("not_positive")
    assert issue(600, rule="procentregeln") == PaidWithSalaryIssue("not_sammaloneregeln")

  def test_counts_only_due_sammaloneregeln_payslips_in_the_year_they_settle(self) -> None:
    runs = [
      paid("2026-03-25", 5000, paid_with_salary=600),
      paid("2026-04-25", paid_with_salary=200, status="draft"),  # not paid yet
      paid("2026-05-25", paid_with_salary=200, status="corrected"),  # superseded
      paid("2026-06-25", paid_with_salary=200, sammaloneregeln=False),  # procentregeln
      paid("2025-12-25", paid_with_salary=200),  # settles 2025, not 2026
      paid("2027-01-10", paid_with_salary=200),  # settles 2027
    ]
    # This payslip's own payment settles 2027, which this payout does not cover.
    owed = owed_on("2027-01-25", runs, rate=0.144, this_run_paid_with_salary=500).owed
    # 14,4 % of 5 000 = 720, less the 600 paid with the March salary.
    assert (owed.owed, owed.paid_with_salary, owed.unpaid) == (720, 600, 120)

  def test_a_final_pay_counts_what_it_pays_with_the_salary_itself(self) -> None:
    """29 §."""
    runs = [paid("2026-03-25", 5000, paid_with_salary=600)]
    owed = owed_on("2026-10-25", runs, final_settlement=True, this_run_variable_pay=1000, this_run_paid_with_salary=120).owed
    assert (owed.variable_pay, owed.owed, owed.paid_with_salary, owed.unpaid) == (6000, 720, 720, 0)

  def test_a_year_corrected_below_what_was_paid_is_never_set_off_against_the_next(self) -> None:
    # 2025: bonus 10 000 paid with its semesterlön, then 5 000 of it clawed back.
    runs = [paid("2025-06-25", 10000, paid_with_salary=1200), paid("2025-09-25", -5000), paid("2026-05-25", 10000)]
    # The 2026 semesterlön is 1 200 at the year end, in a final pay, and in the payout after it.
    assert unpaid_at_2026_end(*runs) == 1200
    assert owed_on("2026-12-25", runs, final_settlement=True).owed.unpaid == 1200
    assert owed_on("2027-01-25", runs).owed.unpaid == 1200

  def test_lowers_the_year_end_liability_the_same_way(self) -> None:
    assert unpaid_at_2026_end(paid("2026-05-25", 5000, paid_with_salary=600), paid("2026-09-25", 2500)) == 300


RUN = "run-2026-01"
EMP = "emp-samma"
SRE = f"sre-{RUN}-{EMP}"
SAMMA = employee(EMP, vacation_rule="sammaloneregeln")
GRUNDLON = ("monthly_salary", "Grundlön", 30000, {})
INVALID = "SALARY_RUN_VARIABLE_VACATION_PAY_WITH_SALARY_INVALID"
type Fields = tuple[str, str, float, dict[str, Any]]


def ob(amount: float) -> Fields:
  return ("ob_weekend", "OB helg", amount, {})


def bonus(amount: float) -> Fields:
  """On the run being calculated OB is derived from worked days (a stored row is replaced); a hand-entered bonus is the
  variable pay the calculation reads as it is."""
  return ("bonus", "Bonus", amount, {})


def with_salary(amount: float, *, marked: bool = True) -> Fields:
  """Semesterlön paid with the salary under a central kollektivavtal (2 a § andra stycket): entered by hand."""
  return ("semesterersattning", "Semesterlön rörliga lönedelar", amount, {"is_vacation_basis": False, "settles_variable_vacation_pay": marked})


def payslip(emp: Row, payment_date: str, *lines: Fields, run_id: str | None = None, status: str = "booked", breakdown: Any = SAMMALONE_BREAKDOWN) -> Row:
  run_id = run_id or f"run-{payment_date[:7]}"
  sre = roster_row(run_id, emp, calculation_breakdown=breakdown)
  return {
    "run": draft_run(run_id, int(payment_date[:4]), int(payment_date[5:7]), payment_date, status=status),
    "sre": sre,
    "lines": [line(sre["id"], f"li-{run_id}-{i}", kind, text, amount, **fields) for i, (kind, text, amount, fields) in enumerate((GRUNDLON, *lines))],
  }


def history_2025(emp: Row = SAMMA) -> list[Row]:
  return [payslip(emp, "2025-03-25", ob(5000)), payslip(emp, "2025-06-25", ob(2500))]


async def calculate(
  db: PayrollDb, history: list[Row], *lines: Fields, emp: Row = SAMMA, payment_date: str = "2026-01-25"
) -> tuple[RunSalaryCalculationResult, Row, list[Row]]:
  """The run calculated: its result, the payslip's row and its semesterersättning lines."""
  everyone = [*history, payslip(emp, payment_date, *lines, run_id=RUN, status="draft", breakdown=None)]
  await db.seed(
    {
      "company_settings": [{"salary_net_rounding": False, "salary_calculation_policy": {}, "salary_vacation_year_basis": "calendar"}],
      "salary_runs": [p["run"] for p in everyone],
      "employees": [emp],
      "salary_run_employees": [p["sre"] for p in everyone],
      "salary_line_items": [li for p in everyone for li in p["lines"]],
    }
  )
  result = await db.calculate(RUN)
  return result, await db.one("salary_run_employees", SRE), await compensation(db)


async def compensation(db: PayrollDb) -> list[Row]:
  return [li for li in await db.lines(SRE) if li["item_type"] == "semesterersattning"]


def payout_step(sre: Row) -> Row:
  return next(s for s in sre["calculation_breakdown"]["steps"] if s["label"].startswith("Semesterlön rörliga lönedelar 2025"))


@pytest.mark.asyncio
class TestRunCalculation:
  async def test_pays_12_percent_of_last_semesterars_variable_pay_in_the_first_run_after_it_once(self, payroll_db: PayrollDb) -> None:
    result, sre, payouts = await calculate(payroll_db, history_2025())
    assert result.ok, result.details
    [payout] = payouts
    expected = {
      "description": "Semesterlön rörliga lönedelar 2025",
      "amount": 900,
      "calculation_source": "vacation_compensation",
      "is_taxable": True,
      "is_avgift_basis": True,
      "is_vacation_basis": False,
    }
    assert {key: payout[key] for key in expected} == expected
    # The payout is semesterlön, not semesterlönegrundande: the accrual is the tillägg only.
    assert (sre["gross_salary"], sre["vacation_accrual"]) == (30900, 268.75)
    assert payout_step(sre)["input"].items() >= {"variable_pay": 7500, "rate": 0.12, "payslips": 2, "already_paid": 0}.items()
    assert any("Semesterlön för rörliga lönedelar" in w for w in result.warnings)

    # Recalculating replaces the row instead of adding a second one.
    assert (await payroll_db.calculate(RUN)).ok
    assert [li["amount"] for li in await compensation(payroll_db)] == [900]
    assert (await payroll_db.one("salary_run_employees", SRE))["gross_salary"] == 30900

  async def test_pays_nothing_when_an_earlier_run_of_the_year_already_paid_it(self, payroll_db: PayrollDb) -> None:
    engine_row = {"is_vacation_basis": False, "calculation_source": "vacation_compensation"}
    already = payslip(SAMMA, "2026-01-20", ("semesterersattning", "Semesterlön rörliga lönedelar 2025", 900, engine_row), run_id="run-december")
    # One run per period in the database: December's salary, paid in January.
    already["run"] |= {"period_year": 2025, "period_month": 12}
    result, sre, payouts = await calculate(payroll_db, [*history_2025(), already])
    assert (result.ok, payouts, sre["gross_salary"]) == (True, [], 30000)

  async def test_accrues_12_percent_of_this_runs_variable_pay_during_the_year(self, payroll_db: PayrollDb) -> None:
    result, sre, payouts = await calculate(payroll_db, [], bonus(5000), payment_date="2026-10-25")
    assert (result.ok, sre["vacation_accrual"], payouts) == (True, 868.75, [])

  async def test_a_final_pay_settles_the_running_year_with_it(self, payroll_db: PayrollDb) -> None:
    """29 §."""
    leaving = {**SAMMA, "employment_end": "2026-01-31"}
    result, _, payouts = await calculate(payroll_db, history_2025(leaving), bonus(1000), emp=leaving)
    assert result.ok, result.details
    assert [(li["description"], li["amount"]) for li in payouts] == [("Semesterlön rörliga lönedelar 2025 och 2026", 1020)]

  async def test_leaves_payslips_calculated_under_procentregeln_out(self, payroll_db: PayrollDb) -> None:
    """Their 12 % base already had the OB."""
    result, _, payouts = await calculate(payroll_db, [payslip(SAMMA, "2025-03-25", ob(5000), breakdown=PROCENT_BREAKDOWN)])
    assert (result.ok, payouts) == (True, [])

  async def test_an_employee_without_variable_pay_is_calculated_as_before(self, new_payroll: Callable[[], Awaitable[PayrollDb]]) -> None:
    result, sre, payouts = await calculate(await new_payroll(), [payslip(SAMMA, "2025-03-25")])
    assert (result.ok, payouts, sre["gross_salary"], sre["vacation_accrual"]) == (True, [], 30000, 268.75)
    assert not any("rörliga lönedelar" in w for w in result.warnings)

    # One more read, and only for a roster with someone on sammalöneregeln.
    counts = []
    for emp in (employee(EMP), SAMMA):
      db = await new_payroll()
      assert (await calculate(db, [], emp=emp))[0].ok
      async with recorded(db.session) as statements:
        assert (await db.calculate(RUN)).ok
      counts.append(sum(op == "select" for _, op in statements))
    assert counts[1] == counts[0] + 1

  async def test_pays_nothing_after_the_semesterar_when_the_years_payslips_paid_it_with_the_salary(self, payroll_db: PayrollDb) -> None:
    monthly = [payslip(SAMMA, "2025-03-25", ob(5000), with_salary(600)), payslip(SAMMA, "2025-06-25", ob(2500), with_salary(300))]
    result, sre, payouts = await calculate(payroll_db, monthly)
    assert (result.ok, payouts, sre["gross_salary"]) == (True, [], 30000)

  async def test_pays_only_what_the_salary_did_not(self, payroll_db: PayrollDb) -> None:
    """An unmarked semesterersättning row settles nothing."""
    partly = [payslip(SAMMA, "2025-03-25", ob(5000), with_salary(600)), payslip(SAMMA, "2025-06-25", ob(2500), with_salary(300, marked=False))]
    result, sre, payouts = await calculate(payroll_db, partly)
    assert result.ok, result.details
    assert [(li["calculation_source"], li["amount"]) for li in payouts] == [("vacation_compensation", 300)]
    assert payout_step(sre)["input"].items() >= {"variable_pay": 7500, "already_paid": 600}.items()

  async def test_accrues_nothing_for_the_variable_pay_this_salary_pays_its_semesterlon_on(self, payroll_db: PayrollDb) -> None:
    result, sre, rows = await calculate(payroll_db, [], bonus(5000), with_salary(600), payment_date="2026-10-25")
    assert result.ok, result.details
    # The tillägg only: 12 % of the bonus was paid with the salary.
    assert (sre["vacation_accrual"], sre["gross_salary"]) == (268.75, 35600)
    # The row is kept as entered, and no payout is derived during the year.
    assert [(li["amount"], li["calculation_source"], li["settles_variable_vacation_pay"]) for li in rows] == [(600, None, True)]

  @pytest.mark.parametrize(("entered", "accrual"), [(with_salary(400), 468.75), (with_salary(600, marked=False), 868.75)])
  async def test_accrues_the_rest_when_the_salary_pays_less_than_the_rate(self, payroll_db: PayrollDb, entered: Fields, accrual: float) -> None:
    result, sre, _ = await calculate(payroll_db, [], bonus(5000), entered, payment_date="2026-10-25")
    assert (result.ok, sre["vacation_accrual"]) == (True, accrual)

  async def test_refuses_a_payslip_that_pays_more_than_its_own_variable_pay_earns(self, new_payroll: Callable[[], Awaitable[PayrollDb]]) -> None:
    """December's OB unpaid, its semesterlön paid with the January salary: the payout after the semesterår would pay it a
    second time."""
    result, sre, rows = await calculate(await new_payroll(), [payslip(SAMMA, "2025-12-25", ob(5000))], with_salary(600))
    assert (result.ok, result.code) == (False, INVALID)
    assert "Lägg raden på samma lönebesked" in (result.message_sv or "")
    # Nothing written: no derived row, and the roster row keeps its seeded figures.
    assert [li["calculation_source"] for li in rows] == [None]
    assert sre["gross_salary"] == 0

    refused, _, _ = await calculate(await new_payroll(), [], bonus(1000), with_salary(600), payment_date="2026-10-25")
    assert (refused.ok, refused.code) == (False, INVALID)

  async def test_refuses_the_mark_on_an_employee_no_longer_on_sammaloneregeln(self, payroll_db: PayrollDb) -> None:
    procent = employee(EMP, vacation_rule="procentregeln")
    result, _, _ = await calculate(payroll_db, [], bonus(5000), with_salary(600), emp=procent, payment_date="2026-10-25")
    assert (result.ok, result.code) == (False, INVALID)
