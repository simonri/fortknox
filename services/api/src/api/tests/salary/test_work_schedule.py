"""Port of src/lib/salary/__tests__/work-schedule.test.ts (15 cases): the arbetsschema-lite divisors.

The load-bearing assertion is the legacy-constant contract: at the default schedule the helpers return 173/21
exactly (not the exact formulas), so existing companies' pay math is unchanged.
"""

import math
from typing import Any

from api.salary.derive_absence_line_items import derive_absence_line_items
from api.salary.work_schedule import daily_divisor, default_day_hours, hourly_divisor, scheduled_hours_per_day


def _close_to(actual: float, expected: float, digits: int = 2) -> bool:
  """vitest toBeCloseTo."""
  return abs(expected - actual) < 10**-digits / 2


class TestHourlyDivisor:
  def test_returns_the_legacy_constant_173_at_the_40h_default(self) -> None:
    assert hourly_divisor(40) == 173
    # The exact formula would be 173.33: asserting the difference keeps the discontinuity deliberate.
    assert not _close_to(hourly_divisor(40), (40 * 52) / 12)

  def test_uses_the_exact_formula_for_non_default_schedules(self) -> None:
    assert hourly_divisor(32) == 138.67
    assert hourly_divisor(20) == 86.67
    assert hourly_divisor(60) == 260

  def test_treats_null_undefined_as_the_default_schedule(self) -> None:
    assert hourly_divisor(None) == 173


class TestDailyDivisor:
  def test_returns_the_legacy_constant_21_at_the_5_day_default(self) -> None:
    assert daily_divisor(5) == 21
    assert not _close_to(daily_divisor(5), (5 * 52) / 12)

  def test_uses_the_exact_formula_for_non_default_schedules(self) -> None:
    assert daily_divisor(4) == 17.33
    assert daily_divisor(3) == 13
    assert daily_divisor(6) == 26

  def test_treats_null_undefined_as_the_default_schedule(self) -> None:
    assert daily_divisor(None) == 21


class TestScheduledHoursPerDay:
  def test_is_hours_per_week_over_workdays_per_week(self) -> None:
    assert scheduled_hours_per_day(40, 5) == 8
    assert scheduled_hours_per_day(37.5, 5) == 7.5
    assert scheduled_hours_per_day(20, 5) == 4
    assert scheduled_hours_per_day(4, 1) == 4
    assert scheduled_hours_per_day(24, 3) == 8

  def test_falls_back_per_field_to_the_40h_5d_default_when_missing_or_not_positive(self) -> None:
    assert scheduled_hours_per_day(None, None) == 8
    assert scheduled_hours_per_day(0, 0) == 8
    assert scheduled_hours_per_day(-4, -1) == 8
    assert scheduled_hours_per_day(math.nan, math.nan) == 8
    assert scheduled_hours_per_day(20, None) == 4
    assert scheduled_hours_per_day(None, 4) == 10

  def test_is_the_expression_run_calculation_used_inline_before_it_was_shared(self) -> None:
    def inline(h: float, w: float) -> float:
      return (h if h > 0 else 40) / (w if w > 0 else 5)

    for h in (0, 4, 7.5, 20, 30, 37.5, 38, 40, 60, 80):
      for w in (0, 1, 2, 3, 4, 5, 6, 7):
        assert scheduled_hours_per_day(h, w) == inline(h, w)


class TestDefaultDayHours:
  def test_is_8_at_the_default_schedule_and_when_the_schedule_is_missing(self) -> None:
    assert default_day_hours(40, 5) == 8
    assert default_day_hours(None, None) == 8

  def test_is_the_employees_scheduled_day_not_8_on_a_part_time_schedule(self) -> None:
    assert default_day_hours(4, 1) == 4
    assert default_day_hours(20, 5) == 4
    assert default_day_hours(37.5, 5) == 7.5
    assert default_day_hours(38, 5) == 7.6
    assert default_day_hours(30, 4) == 7.5

  def test_rounds_a_repeating_quotient_up_to_two_decimals_never_on_float_noise(self) -> None:
    assert default_day_hours(40, 3) == 13.34
    assert default_day_hours(40, 6) == 6.67
    assert default_day_hours(40, 7) == 5.72
    # 38 / 5 * 100 is 760.0000000000001 in floating point.
    assert default_day_hours(38, 5) == 7.6
    assert default_day_hours(5.5, 5) == 1.1

  def test_never_exceeds_what_the_hours_columns_accept(self) -> None:
    assert default_day_hours(80, 1) == 24
    assert default_day_hours(60, 2) == 24

  def test_always_weighs_as_exactly_one_day_in_the_engine_across_schedules(self) -> None:
    hours = 0.5
    while hours <= 80:
      for days in range(1, 8):
        per_day = scheduled_hours_per_day(hours, days)
        if per_day > 24:
          continue
        entered = default_day_hours(hours, days)
        # The engine's day share: min(1, hours / scheduled hours per day).
        assert min(1, entered / per_day) == 1
        assert entered - per_day < 0.01
      hours += 0.5

  def test_one_default_sick_day_on_a_4h_one_day_week_is_one_day_in_the_derivation(self) -> None:
    config: dict[str, Any] = {"sjuklonRate": 0.8, "karensavdragFactor": 0.2, "maxKarensavdragPerYear": 10}
    result = derive_absence_line_items(
      monthly_salary=4000,
      payroll_config=config,
      period_days=[{"absence_date": "2026-08-12", "absence_type": "sick", "hours": default_day_hours(4, 1)}],
      lookback_sick_dates=[],
      vab_days_ytd=0,
      parental_days_pregnancy_ytd=0,
      hours_per_day=scheduled_hours_per_day(4, 1),
      hours_per_week=4,
      workdays_per_week=1,
      daily_divisor=daily_divisor(1),
    )
    assert result["aggregated"]["sickDays"] == 1
    sick_pay = [li for li in result["lineItems"] if li["item_type"] == "sick_day2_14"]
    assert len(sick_pay) == 1
    assert sick_pay[0]["quantity"] == 1
    assert len([li for li in result["lineItems"] if li["item_type"] == "sick_karens"]) == 1
