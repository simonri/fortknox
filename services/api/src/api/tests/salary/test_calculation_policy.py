"""Port of src/lib/salary/__tests__/calculation-policy.test.ts (25 cases): the policy schemas, the one-off tax
helpers, calendarLeaveDeduction (long_leave = calendar_after_five_workdays) and monthlyBaseSalary (partial_month)."""

import math
from datetime import date, timedelta
from typing import Any

import pytest
from api.common.zod import parse, safe_parse, zod_output
from api.salary.calculation_engine import monthly_base_salary
from api.salary.calculation_policy import (
  DEFAULT_SALARY_CALCULATION_POLICY,
  SALARY_CALCULATION_POLICY_KEYS,
  SALARY_CALCULATION_POLICY_OPTIONS,
  SalaryCalculationPolicyPatchSchema,
  SalaryCalculationPolicySchema,
  parse_policy,
)
from api.salary.calendar_leave import calendar_leave_deduction
from api.salary.one_off_tax import group_one_off_bases_by_rate, one_off_tax_for_group, validate_one_off_tax_line


class TestSalaryCalculationPolicySchema:
  def test_fills_every_convention_with_its_default_from_an_empty_object(self) -> None:
    assert parse_policy({}) == {
      "partial_month": "workdays",
      "sick_rate": "daily_divisor",
      "long_leave": "workdays",
      "leave_context": "all_registered",
      "net_rounding": "up",
      "one_off_tax_rounding": "truncate",
      "vacation_day_value": "daily_divisor",
    }
    assert DEFAULT_SALARY_CALCULATION_POLICY == parse_policy({})

  def test_keeps_the_first_option_of_every_convention_as_its_default(self) -> None:
    for key in SALARY_CALCULATION_POLICY_KEYS:
      assert DEFAULT_SALARY_CALCULATION_POLICY[key] == SALARY_CALCULATION_POLICY_OPTIONS[key][0]

  def test_rejects_misspelled_or_unsupported_conventions_and_unknown_keys(self) -> None:
    for bad in ({"partial_month": "calender"}, {"unknown": 1}, {"sick_rate": "daily"}, []):
      assert not safe_parse(SalaryCalculationPolicySchema, bad).success

  def test_patch_schema_carries_only_the_supplied_keys_without_defaults(self) -> None:
    assert zod_output(parse(SalaryCalculationPolicyPatchSchema, {"sick_rate": "annual_hourly"})) == {"sick_rate": "annual_hourly"}
    assert zod_output(parse(SalaryCalculationPolicyPatchSchema, {})) == {}
    assert not safe_parse(SalaryCalculationPolicyPatchSchema, {"net_rounding": "down"}).success
    assert not safe_parse(SalaryCalculationPolicyPatchSchema, {"extra": "x"}).success


BASE = {"item_type": "bonus", "amount": 5000, "is_taxable": True, "is_gross_deduction": False, "is_net_deduction": False}


class TestOneOffTaxHelpers:
  def test_accepts_a_percentage_on_a_positive_taxable_addition_of_an_eligible_type(self) -> None:
    for item_type in ("bonus", "commission", "other", "correction", "semesterersattning"):
      assert validate_one_off_tax_line({**BASE, "item_type": item_type, "one_off_tax_percent": 30}) is None
    assert validate_one_off_tax_line({**BASE, "one_off_tax_percent": 0}) is None
    assert validate_one_off_tax_line({**BASE, "one_off_tax_percent": 100}) is None

  def test_a_line_without_a_percentage_is_always_acceptable(self) -> None:
    assert validate_one_off_tax_line({**BASE, "one_off_tax_percent": None}) is None
    assert validate_one_off_tax_line({**BASE, "item_type": "benefit_car", "amount": -1, "is_net_deduction": True}) is None

  def test_rejects_the_percentage_on_deductions_benefits_non_taxable_rows_non_positive_amounts_and_out_of_range_rates(self) -> None:
    bad: list[dict[str, Any]] = [
      {**BASE, "one_off_tax_percent": 101},
      {**BASE, "one_off_tax_percent": -0.5},
      {**BASE, "one_off_tax_percent": math.nan},
      {**BASE, "one_off_tax_percent": 30, "amount": 0},
      {**BASE, "one_off_tax_percent": 30, "amount": -2500},
      {**BASE, "one_off_tax_percent": 30, "is_taxable": False},
      {**BASE, "one_off_tax_percent": 30, "is_gross_deduction": True},
      {**BASE, "one_off_tax_percent": 30, "is_net_deduction": True},
      {**BASE, "one_off_tax_percent": 30, "item_type": "benefit_car"},
      {**BASE, "one_off_tax_percent": 30, "item_type": "overtime"},
    ]
    for line in bad:
      assert "Engångsskatt" in (validate_one_off_tax_line(line) or "")

  def test_groups_bases_per_rate_in_ore_exact_arithmetic(self) -> None:
    grouped = group_one_off_bases_by_rate(
      [
        {"amount": 0.1, "oneOffTaxPercent": 30},
        {"amount": 0.2, "oneOffTaxPercent": 30},
        {"amount": 1000, "oneOffTaxPercent": 34},
        {"amount": 999, "oneOffTaxPercent": None},
        {"amount": 5},
      ]
    )
    assert [(rate, float(basis)) for rate, basis in grouped.items()] == [(30, 0.3), (34, 1000)]

  def test_truncates_by_statute_and_rounds_to_nearest_only_as_the_compatibility_convention(self) -> None:
    assert one_off_tax_for_group(1001.99, 32, "truncate") == 320
    assert one_off_tax_for_group(1001.99, 32, "nearest") == 321
    assert one_off_tax_for_group(4, 34, "truncate") == 1
    assert one_off_tax_for_group(2, 34, "truncate") == 0
    assert one_off_tax_for_group(0.4, 34, "nearest") == 0


def weekdays(start: str, end: str, hours: float = 8, type_: str = "parental") -> list[dict[str, Any]]:
  """Mon-Fri rows between two dates, one leave type, same hours."""
  rows = []
  d = date.fromisoformat(start)
  while d <= date.fromisoformat(end):
    if d.weekday() < 5:
      rows.append({"absence_date": d.isoformat(), "absence_type": type_, "hours": hours})
    d += timedelta(days=1)
  return rows


# July 2037: the 1st is a Wednesday, the 13th a Monday. 50 000 kr: daily rate 2 380,95 (/21), calendar rate
# 1 643,84 (x 12 / 365).
INPUT: dict[str, Any] = {"monthly_salary": 50000, "hours_per_day": 8, "daily_divisor": 21, "period_start": "2037-07-01", "period_end": "2037-07-31"}


def leave(**over: Any) -> float:
  return calendar_leave_deduction(**{**INPUT, **over})


class TestCalendarLeaveDeduction:
  def test_prices_an_episode_of_at_most_five_working_days_per_working_day(self) -> None:
    assert leave(days=weekdays("2037-07-13", "2037-07-17")) == 11904.75

  def test_prices_a_longer_episode_per_calendar_day_intervening_weekends_included(self) -> None:
    assert leave(days=weekdays("2037-07-02", "2037-07-17")) == 26301.44

  def test_lets_prior_month_context_lengthen_the_episode_without_deducting_the_prior_month_days_again(self) -> None:
    assert leave(days=weekdays("2037-06-15", "2037-07-03")) == 4931.52

  def test_deducts_exactly_one_monthly_salary_for_a_complete_calendar_month(self) -> None:
    assert leave(days=weekdays("2037-06-15", "2037-08-10")) == 50000

  def test_weights_a_complete_month_of_partial_leave_by_its_extent(self) -> None:
    assert leave(days=weekdays("2037-07-01", "2037-07-31", 2)) == 12500

  def test_does_not_bridge_an_unreported_working_day(self) -> None:
    assert leave(days=[*weekdays("2037-07-02", "2037-07-03"), *weekdays("2037-07-09", "2037-07-10")]) == 9523.8

  def test_never_charges_a_whole_monthly_salary_for_a_partial_deviation_window(self) -> None:
    assert leave(period_start="2037-07-13", period_end="2037-07-17", days=weekdays("2037-07-13", "2037-07-17")) == 11904.75

  def test_prices_a_window_over_two_months_month_by_month(self) -> None:
    window = {"period_start": "2037-07-01", "period_end": "2037-08-31"}
    # Away all of August only, then both months.
    assert leave(**window, days=weekdays("2037-08-01", "2037-08-31")) == 50000
    assert leave(**window, days=weekdays("2037-07-01", "2037-08-31")) == 100000

  def test_charges_a_part_that_holds_only_weekend_days_of_an_episode(self) -> None:
    # 2026-10-31 is a Saturday: the window charges Oct 31 through Nov 6, 7 calendar days.
    window = {"period_start": "2026-10-31", "period_end": "2026-11-30"}
    days = [*weekdays("2026-10-26", "2026-10-30"), *weekdays("2026-11-02", "2026-11-06")]
    assert leave(**window, days=days) == 11506.88
    assert leave(**window, days=days, calendar_from_start=True) == 11506.88

  def test_prices_a_window_that_starts_mid_month_by_calendar_days_then_the_full_month(self) -> None:
    # Oct 16-31 is 16 calendar days at 1 643,84; November in full is the monthly salary.
    assert leave(period_start="2026-10-16", period_end="2026-11-30", days=weekdays("2026-10-16", "2026-11-30")) == 76301.44

  def test_prices_sick_day_15_plus_per_calendar_day_from_the_first_day(self) -> None:
    assert leave(days=weekdays("2037-07-13", "2037-07-15", 8, "sick"), calendar_from_start=True) == 4931.52

  def test_caps_several_rows_on_one_date_at_a_full_day_and_treats_a_row_without_hours_as_a_full_day(self) -> None:
    assert leave(days=[*weekdays("2037-07-13", "2037-07-17"), *weekdays("2037-07-13", "2037-07-17")]) == 11904.75
    assert leave(days=[{**d, "hours": 0} for d in weekdays("2037-07-13", "2037-07-17")]) == 11904.75

  def test_returns_0_for_no_rows_and_refuses_an_impossible_schedule_or_period(self) -> None:
    assert leave(days=[]) == 0
    with pytest.raises(ValueError, match="Ogiltig period"):
      leave(hours_per_day=0, days=[])
    with pytest.raises(ValueError, match="Ogiltig period"):
      leave(period_start="2037-08-01", days=[])


# August 2037: the 1st is a Saturday, the 10th a Monday. 16 of 21 workdays employed, 22 of 31 calendar days.
ARGS: dict[str, Any] = {
  "monthlySalary": 42000,
  "employmentDegree": 100,
  "employmentStart": "2037-08-10",
  "periodStart": "2037-08-01",
  "periodEnd": "2037-08-31",
}
CALENDAR = parse_policy({"partial_month": "annual_calendar_days"})


class TestMonthlyBaseSalary:
  def test_prorates_by_workdays_by_default_and_by_rounded_calendar_day_rate_under_annual_calendar_days(self) -> None:
    assert monthly_base_salary(ARGS) == 32000
    assert monthly_base_salary({**ARGS, "calculationPolicy": DEFAULT_SALARY_CALCULATION_POLICY}) == 32000
    assert monthly_base_salary({**ARGS, "calculationPolicy": CALENDAR}) == 30378.04

  def test_pays_the_full_salary_for_a_full_month_under_both_conventions(self) -> None:
    full = {**ARGS, "employmentStart": "2037-08-01"}
    assert monthly_base_salary(full) == 42000
    assert monthly_base_salary({**full, "calculationPolicy": CALENDAR}) == 42000
    # Employment from Monday the 3rd covers every workday but only 29 of 31 calendar days.
    monday = {**ARGS, "employmentStart": "2037-08-03"}
    assert monthly_base_salary(monday) == 42000
    assert monthly_base_salary({**monday, "calculationPolicy": CALENDAR}) == 40043.78

  def test_applies_the_employment_degree_before_prorating_and_pays_nothing_outside_the_employment(self) -> None:
    half = {**ARGS, "employmentDegree": 50, "calculationPolicy": CALENDAR}
    assert monthly_base_salary(half) == 15189.02
    assert monthly_base_salary({**half, "employmentEnd": "2037-07-31"}) == 0
