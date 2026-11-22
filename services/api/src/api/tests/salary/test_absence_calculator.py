"""Ports of src/lib/salary/__tests__/absence-calculator.test.ts (18 cases) and work-schedule-threading.test.ts
(5 cases): the absence calculators and a part-time schedule's divisor flowing into the day valuations."""

import pytest
from api.money import js_math_round
from api.salary.absence_calculator import calculate_parental_leave_deduction, calculate_sjuklon, calculate_vab_deduction, calculate_vacation_pay
from api.salary.calculation_engine import calculate_vacation_accrual
from api.salary.derive_absence_line_items import derive_absence_line_items
from api.salary.work_schedule import daily_divisor

CONFIG = {"sjuklonRate": 0.8, "karensavdragFactor": 0.2, "maxKarensavdragPerYear": 10}


def r(x: float) -> float:
  return js_math_round(x * 100) / 100


class TestCalculateSjuklon:
  def test_calculates_karensavdrag_correctly_20_percent_of_weekly_sjuklon(self) -> None:
    expected_weekly = r(30000 * 12 / 52 * 0.80)
    assert calculate_sjuklon(30000, 1, CONFIG)["karensavdrag"] == r(expected_weekly * 0.20)

  def test_calculates_sjuklon_day_2_14_at_80_percent(self) -> None:
    result = calculate_sjuklon(30000, 5, CONFIG)
    assert result["sjuklonDays"] == 4
    assert result["sjuklonAmount"] == r(r(30000 / 21) * 0.80 * 4)

  def test_caps_sjuklon_days_at_13(self) -> None:
    assert calculate_sjuklon(30000, 20, CONFIG)["sjuklonDays"] == 13

  def test_handles_1_day_sickness_karens_only(self) -> None:
    result = calculate_sjuklon(30000, 1, CONFIG)
    assert (result["sjuklonDays"], result["sjuklonAmount"]) == (0, 0)
    assert result["karensavdrag"] > 0

  def test_skips_karensavdrag_for_aterinsjuknande(self) -> None:
    result = calculate_sjuklon(30000, 3, CONFIG, True)
    assert (result["karensavdrag"], result["sjuklonDays"]) == (0, 3)

  def test_returns_calculation_steps_for_transparency(self) -> None:
    steps = calculate_sjuklon(30000, 5, CONFIG)["steps"]
    assert len(steps) >= 4
    assert any(s["label"] == "Karensavdrag" for s in steps)
    assert any(s["label"] == "Sjuklön dag 2-14" for s in steps)

  def test_calculates_total_deduction_correctly(self) -> None:
    result = calculate_sjuklon(30000, 5, CONFIG)
    normal_pay = r(r(30000 / 21) * 5)
    assert result["totalDeduction"] == r(normal_pay - result["sjuklonAmount"] + result["karensavdrag"])


class TestCalculateVabDeduction:
  def test_calculates_daily_rate_deduction(self) -> None:
    assert calculate_vab_deduction(30000, 3)["deduction"] == r(30000 / 21 * 3)

  def test_marks_as_semesterlonegrundande_within_120_days(self) -> None:
    assert calculate_vab_deduction(30000, 5, 100)["semesterGrundande"] is True

  def test_marks_as_not_semesterlonegrundande_after_120_days(self) -> None:
    assert calculate_vab_deduction(30000, 5, 118)["semesterGrundande"] is False


class TestCalculateParentalLeaveDeduction:
  def test_calculates_daily_rate_deduction(self) -> None:
    assert calculate_parental_leave_deduction(30000, 10)["deduction"] == r(r(30000 / 21) * 10)

  def test_marks_as_semesterlonegrundande_within_120_days_per_pregnancy(self) -> None:
    assert calculate_parental_leave_deduction(30000, 10, 100)["semesterGrundande"] is True


def _pay(**over: object) -> dict[str, object]:
  base: dict[str, object] = {
    "monthly_salary": 30000,
    "vacation_days_taken": 5,
    "vacation_rule": "procentregeln",
    "semestertillagg_rate": 0.0043,
    "vacation_days_per_year": 25,
  }
  return calculate_vacation_pay(**{**base, **over})  # type: ignore[arg-type]


class TestCalculateVacationPay:
  def test_calculates_sammaloneregeln_tillagg(self) -> None:
    result = _pay(monthly_salary=40000, vacation_rule="sammaloneregeln")
    assert result["tillagg"] == r(40000 * 0.0043 * 5)
    assert result["amount"] == r(40000 * 0.0043 * 5)

  def test_uses_0_8_percent_cba_rate_when_specified(self) -> None:
    assert _pay(monthly_salary=40000, vacation_rule="sammaloneregeln", semestertillagg_rate=0.008)["tillagg"] == r(40000 * 0.008 * 5)

  def test_calculates_procentregeln_at_12_percent(self) -> None:
    per_day = r(r(r(30000 * 12) * 0.12) / 25)
    assert _pay()["amount"] == r(per_day * 5)

  def test_uses_the_kollektivavtal_rate_under_procentregeln_when_set(self) -> None:
    result = _pay(vacation_pay_rate=0.135)
    per_day = r(r(r(30000 * 12) * 0.135) / 25)
    assert result["amount"] == r(per_day * 5)
    assert result["steps"][0]["label"] == "Semesterlön (procentregeln 13.5%)"
    assert result["steps"][0]["input"]["rate"] == 0.135

  def test_sammaloneregeln_ignores_the_kollektivavtal_rate(self) -> None:
    assert _pay(vacation_rule="sammaloneregeln", vacation_pay_rate=0.135)["amount"] == _pay(vacation_rule="sammaloneregeln")["amount"]

  def test_uses_14_4_percent_for_30_plus_vacation_days(self) -> None:
    per_day = r(r(r(30000 * 12) * 0.144) / 30)
    assert _pay(vacation_days_per_year=30)["amount"] == r(per_day * 5)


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
