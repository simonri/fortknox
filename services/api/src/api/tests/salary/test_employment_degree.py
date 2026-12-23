"""Port of src/lib/salary/__tests__/employment-degree.test.ts (12 cases).

employees.monthly_salary is the FULL-TIME salary; employment_degree says how much of it the employee earns. The
engine's Step 1 always applied the degree, but the absence derivation, the premium hourly rate and the vacation day
value read the column raw (issue #2879): a 10 % employee on 50 000 had a karensavdrag of 1 846,15 taken off a 5 000
payslip. degree_adjusted_monthly_salary is the one definition every money consumer of monthly_salary goes through.
The source pins keep the three raw readers from coming back (pinned on the Python ports), and the end-to-end case is
the customer's report.
"""

import inspect
import re
from pathlib import Path

import pytest
from api.money import js_math_round
from api.salary import run_calculation, semesterberedning, shift_premium_engine
from api.salary.derive_absence_line_items import derive_absence_line_items
from api.salary.semesterberedning import day_value_sek
from api.salary.work_schedule import daily_divisor, degree_adjusted_monthly_salary, scheduled_hours_per_day

API_ROOT = Path(__file__).resolve().parents[2]


class TestDegreeAdjustedMonthlySalary:
  def test_is_monthly_x_degree_over_100_rounded_to_ore(self) -> None:
    assert degree_adjusted_monthly_salary(50000, 10) == 5000
    assert degree_adjusted_monthly_salary(30000, 50) == 15000
    assert degree_adjusted_monthly_salary(33333, 33) == 10999.89
    assert degree_adjusted_monthly_salary(35000, 75) == 26250

  def test_is_the_identity_at_100_percent_and_when_the_degree_is_missing(self) -> None:
    assert degree_adjusted_monthly_salary(30000, 100) == 30000
    assert degree_adjusted_monthly_salary(30000, None) == 30000

  def test_treats_a_missing_salary_as_0(self) -> None:
    assert degree_adjusted_monthly_salary(None, 50) == 0
    assert degree_adjusted_monthly_salary(0, 10) == 0

  def test_is_the_expression_the_engine_and_create_run_used_inline_before_it_was_shared(self) -> None:
    def inline(m: float, d: float) -> float:
      return js_math_round(m * (d / 100) * 100) / 100

    for m in (0, 1, 12345.67, 25000, 30000, 33333, 50000, 99999.99):
      for d in (1, 10, 25, 33, 50, 62.5, 75, 80, 100):
        assert degree_adjusted_monthly_salary(m, d) == inline(m, d)


CONFIG = {"sjuklonRate": 0.8, "karensavdragFactor": 0.2, "maxKarensavdragPerYear": 10}


def _derive(monthly_salary: float) -> dict:
  return derive_absence_line_items(
    monthly_salary=monthly_salary,
    payroll_config=CONFIG,
    period_days=[{"absence_date": "2026-09-07", "absence_type": "sick", "hours": 4}],
    lookback_sick_dates=[],
    vab_days_ytd=0,
    parental_days_pregnancy_ytd=0,
    hours_per_day=scheduled_hours_per_day(4, 1),
    daily_divisor=daily_divisor(1),
    hours_per_week=4,
    workdays_per_week=1,
  )


class TestTheCustomerCase:
  """50 000 at 10 %, scheduled 4 h on 1 day a week."""

  def test_takes_the_karensavdrag_off_the_pay_she_earns_not_the_full_time_salary(self) -> None:
    fixed = _derive(degree_adjusted_monthly_salary(50000, 10))
    karens = next(li for li in fixed["lineItems"] if li["item_type"] == "sick_karens")
    # 20 % of one week's sjuklön on 5 000: r(r(5000 x 12 / 52 x 0.8) x 0.2).
    assert abs(karens["amount"]) == 184.62

    # What the raw column produced: the same deduction on 50 000, ten times the base salary line the payslip pays.
    raw = _derive(50000)
    raw_karens = next(li for li in raw["lineItems"] if li["item_type"] == "sick_karens")
    assert abs(raw_karens["amount"]) == 1846.15

  def test_prices_her_hour_like_a_full_timer_on_the_same_monthly_salary(self) -> None:
    # 5 000 x 12 / (52 x 4) and 50 000 x 12 / (52 x 40) are the same hour.
    part_time = (degree_adjusted_monthly_salary(50000, 10) * 12) / (52 * 4)
    full_time = (degree_adjusted_monthly_salary(50000, 100) * 12) / (52 * 40)
    assert part_time == pytest.approx(full_time, abs=5e-7)


EMP = {
  "vacation_rule": "procentregeln",
  "vacation_days_per_year": 25,
  "vacation_pay_rate": None,
  "salary_type": "monthly",
  "monthly_salary": 30000,
  "employment_degree": 50,
  "hourly_rate": None,
  "hours_per_week": 20,
  "workdays_per_week": 5,
}


class TestDayValueSekAppliesTheDegree:
  def test_procentregeln_12_percent_of_the_annual_pay_actually_earned(self) -> None:
    # 15000 x 12 x 0.12 / 25 = 864 (was 1728 from the full-time salary).
    assert day_value_sek(EMP) == 864
    assert day_value_sek({**EMP, "employment_degree": 100}) == 1728

  def test_sammaloneregeln_a_day_of_the_pay_actually_earned_plus_tillagg_on_it(self) -> None:
    # 15000 / 21 + 15000 x 0.0043 = 714.29 + 64.5 = 778.79
    assert day_value_sek({**EMP, "vacation_rule": "sammaloneregeln"}) == 778.79


class TestSourcePins:
  """No consumer reads monthly_salary raw as money (the TS's pins on run-calculation.ts and semesterberedning.ts,
  held on their Python ports)."""

  RUN_CALCULATION = inspect.getsource(run_calculation)

  def test_the_absence_derivation_is_fed_the_degree_adjusted_salary(self) -> None:
    call = re.search(r"load_and_derive_absence\([\s\S]*?\n\s*\)", self.RUN_CALCULATION)
    assert call is not None, "load_and_derive_absence call not found"
    assert 'monthly_salary=0 if hourly_pay else degree_adjusted_monthly_salary(run_monthly_salary, emp.get("employment_degree"))' in call.group(0)
    # run_monthly_salary: the row's monthly salary, or the employee's after a switch of pay type (crm#1337).
    assert not re.search(r"monthly_salary=(sre(\.get\(\"monthly_salary\"\)|\[\"monthly_salary\"\])|run_monthly_salary\b)", call.group(0))

  def test_the_premium_hourly_rate_is_derived_from_the_degree_adjusted_salary(self) -> None:
    # The pay basis lives in the engine (premium_pay_basis), so the settings example prices the same way.
    fn = inspect.getsource(shift_premium_engine.premium_pay_basis)
    assert 'degree_adjusted_monthly_salary(full_time, emp.get("employment_degree"))' in fn
    assert re.search(r"hourly_rate=round_ore_double\(actual / hourly_divisor", fn)
    assert "premium_pay_basis(" in self.RUN_CALCULATION

  def test_the_vacation_day_value_is_derived_from_the_degree_adjusted_salary(self) -> None:
    fn = inspect.getsource(semesterberedning.day_value_sek)
    assert 'degree_adjusted_monthly_salary(emp.get("monthly_salary"), emp.get("employment_degree"))' in fn
    assert not re.search(r"monthly = emp(\.get\(\"monthly_salary\"\)|\[\"monthly_salary\"\])", fn)

  def test_every_employee_select_that_feeds_day_value_sek_carries_employment_degree(self) -> None:
    # The callers hand their row to day_value_sek, so a select without the column would value part-timers at 100 %.
    # Accounted's callers (the year-close, the v1 vacation-balance route, the MCP server) land in later chunks; every
    # Python module that calls it is checked as it arrives.
    callers = [p for p in API_ROOT.rglob("*.py") if "tests" not in p.parts and "day_value_sek(" in p.read_text(encoding="utf-8")]
    assert API_ROOT / "salary" / "semesterberedning.py" in callers
    for path in callers:
      text = path.read_text(encoding="utf-8")
      selects = re.findall(r"SELECT[^;\"]*\bvacation_rule\b[^;\"]*", text)
      for select in selects:
        assert "employment_degree" in select or select.strip().startswith("SELECT *"), f"{path}: {select}"
