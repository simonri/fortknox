"""Port of src/lib/salary/__tests__/work-schedule-threading.test.ts (5 cases): a part-time schedule's divisor flowing
into the day valuations."""

import pytest
from api.money import js_math_round
from api.salary.absence_calculator import calculate_parental_leave_deduction, calculate_sjuklon, calculate_vab_deduction
from api.salary.calculation_engine import calculate_vacation_accrual
from api.salary.derive_absence_line_items import derive_absence_line_items
from api.salary.work_schedule import daily_divisor

CONFIG = {"sjuklonRate": 0.8, "karensavdragFactor": 0.2, "maxKarensavdragPerYear": 10}


def r(x: float) -> float:
  return js_math_round(x * 100) / 100


class TestNonDefaultScheduleFourDayWeek:
  """work-schedule-threading.test.ts: a 4-day week (divisor 17.33)."""

  divisor = daily_divisor(4)

  def test_vab_deduction_uses_the_schedule_divisor(self) -> None:
    four_day = calculate_vab_deduction(30000, 2, 0, self.divisor)
    five_day = calculate_vab_deduction(30000, 2, 0)
    assert (four_day["deduction"], five_day["deduction"]) == (3462.2, 2857.14)

  def test_parental_leave_deduction_uses_the_schedule_divisor(self) -> None:
    assert calculate_parental_leave_deduction(30000, 1, 0, self.divisor)["deduction"] == 1731.1

  def test_sjuklon_daily_rate_scales_while_the_weekly_karens_base_does_not(self) -> None:
    four_day = calculate_sjuklon(30000, 3, CONFIG, False, self.divisor)
    five_day = calculate_sjuklon(30000, 3, CONFIG, False)
    assert (four_day["dailyRate"], five_day["dailyRate"]) == (1731.1, 1428.57)
    assert four_day["karensavdrag"] == five_day["karensavdrag"]

  def test_derived_sick_and_unpaid_leave_line_items_use_the_schedule_divisor(self) -> None:
    days = [("2026-04-06", "sick"), ("2026-04-07", "sick"), ("2026-04-08", "unpaid_leave")]
    result = derive_absence_line_items(
      monthly_salary=30000,
      payroll_config=CONFIG,
      period_days=[{"absence_date": d, "absence_type": t, "hours": 8} for d, t in days],
      lookback_sick_dates=[],
      vab_days_ytd=0,
      parental_days_pregnancy_ytd=0,
      daily_divisor=self.divisor,
    )
    sjuklon = next(li for li in result["lineItems"] if li["item_type"] == "sick_day2_14")
    assert sjuklon["quantity"] == 2
    assert abs(sjuklon["amount"]) == pytest.approx(2 * (1731.1 - 1731.1 * 0.8), abs=0.05)
    unpaid = next(li for li in result["lineItems"] if li["item_type"] == "unpaid_leave")
    assert unpaid["amount"] == -1731.1

  def test_sammaloneregeln_accrual_does_not_take_the_schedule_divisor(self) -> None:
    accrual = calculate_vacation_accrual(
      monthly_salary=30000, vacation_rule="sammaloneregeln", vacation_days_per_year=25, semestertillagg_rate=0.0043, vacation_basis=30000
    )
    assert accrual["accrual"] == pytest.approx(268.75, abs=0.005)
