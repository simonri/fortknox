"""Port of src/lib/salary/__tests__/vacation-net-days.test.ts (9 cases): the days off a year's paid semesterdagar give on
a short week (Semesterlagen 4, 3 a and 12 a §§)."""

import math

import pytest
from api.salary.vacation_net_days import days_off_per_year, paid_days_as_days_off, paid_days_per_day_off, round_paid_days, stored_paid_days_per_day_off


class TestDaysOffPerYear:
  @pytest.mark.parametrize(
    ("workdays", "days_off"),
    # 3.67 is an irregular schedule's average: 18.35, so 19 days off.
    [(4, 20), (3.5, 18), (3, 15), (2.5, 13), (2, 10), (1, 5), (3.67, 19)],
  )
  def test_the_published_table_for_25_paid_days_rounded_up_to_whole_days(self, workdays: float, days_off: int) -> None:
    assert days_off_per_year(25, workdays) == days_off

  def test_scales_an_agreed_entitlement_above_25_the_same_way(self) -> None:
    assert days_off_per_year(30, 4) == 24

  def test_does_not_round_a_whole_result_up_on_float_noise(self) -> None:
    assert days_off_per_year(25, 4.2) == 21
    # Not in the TS test, whose 25 x 4.2 / 5 is exact: 25 x 4.4 / 5 is 22.000000000000004 in floating point.
    assert days_off_per_year(25, 4.4) == 22

  def test_leaves_five_days_or_more_a_missing_schedule_and_zero_days_unchanged(self) -> None:
    assert [days_off_per_year(25, workdays) for workdays in (5, 6, 7, None, 0)] == [25] * 5
    assert days_off_per_year(0, 4) == 0


class TestPaidDaysPerDayOff:
  def test_is_the_paid_days_over_the_days_off(self) -> None:
    assert paid_days_per_day_off(25, 4) == 1.25
    assert paid_days_per_day_off(25, 2) == 2.5
    assert paid_days_per_day_off(25, 3.5) == pytest.approx(25 / 18, abs=1e-12)

  def test_is_one_for_one_at_five_days_or_more_without_a_schedule_and_without_days(self) -> None:
    assert [paid_days_per_day_off(25, workdays) for workdays in (5, 7, None)] == [1, 1, 1]
    assert paid_days_per_day_off(0, 4) == 1


def test_a_stored_null_or_non_positive_factor_is_one_for_one() -> None:
  assert [stored_paid_days_per_day_off(factor) for factor in (1.25, None, 0, -2)] == [1.25, 1, 1, 1]


def test_shows_paid_days_as_the_days_off_they_give() -> None:
  assert [paid_days_as_days_off(*args) for args in ((25, 1.25), (5, 1.25), (25, 25 / 18), (7, 1))] == [20, 4, 18, 7]


def test_round_paid_days_keeps_four_decimals_and_passes_zero_and_non_finite_through() -> None:
  assert [round_paid_days(n) for n in (25 / 18, 1.25, 0)] == [1.3889, 1.25, 0]
  assert math.isnan(round_paid_days(math.nan))
