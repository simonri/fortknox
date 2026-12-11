"""Port of src/lib/company/__tests__/auto-lock.test.ts (api.companies.auto_lock)."""

from typing import Any

from api.common.dates import add_days_iso
from api.companies.auto_lock import auto_lock_floor, auto_lock_target


def floor_by_walking(today: str, days: int) -> str:
  """The definition spelled out the slow way: walk back from today to the first day that is a month end and lies at
  least `days` days back."""
  day = add_days_iso(today, -days)
  while add_days_iso(day, 1)[8:] != "01":
    day = add_days_iso(day, -1)
  return day


class TestAutoLockFloor:
  def test_is_the_newest_month_end_the_chosen_number_of_days_back_30_60_90_on_2026_11_17(self) -> None:
    assert auto_lock_floor("2026-11-17", 30) == "2026-09-30"
    assert auto_lock_floor("2026-11-17", 60) == "2026-08-31"
    assert auto_lock_floor("2026-11-17", 90) == "2026-07-31"

  def test_locks_a_month_on_the_day_the_days_have_passed_not_the_day_after(self) -> None:
    # September ends 2026-09-30; 30 days later is 2026-10-30.
    assert auto_lock_floor("2026-10-29", 30) == "2026-08-31"
    assert auto_lock_floor("2026-10-30", 30) == "2026-09-30"
    assert auto_lock_floor("2026-10-31", 30) == "2026-09-30"

  def test_ends_february_on_the_29th_in_a_leap_year_and_on_the_28th_otherwise(self) -> None:
    assert auto_lock_floor("2028-03-29", 30) == "2028-01-31"
    assert auto_lock_floor("2028-03-30", 30) == "2028-02-29"
    assert auto_lock_floor("2027-03-29", 30) == "2027-01-31"
    assert auto_lock_floor("2027-03-30", 30) == "2027-02-28"

  def test_crosses_a_year_boundary(self) -> None:
    assert auto_lock_floor("2027-01-29", 30) == "2026-11-30"
    assert auto_lock_floor("2027-01-30", 30) == "2026-12-31"
    assert auto_lock_floor("2027-03-30", 90) == "2026-11-30"
    assert auto_lock_floor("2027-03-31", 90) == "2026-12-31"
    assert auto_lock_floor("2027-01-01", 1) == "2026-12-31"

  def test_agrees_with_the_definition_walked_day_by_day_for_every_day_of_a_normal_year_and_a_leap_year(self) -> None:
    for days in [1, 30, 31, 45, 60, 90, 365]:
      today = "2027-01-01"
      while today < "2029-01-01":
        assert auto_lock_floor(today, days) == floor_by_walking(today, days), f"{today}, {days} days"
        today = add_days_iso(today, 1)


def target(days: Any, locked_through: str | None) -> str | None:
  return auto_lock_target({"auto_lock_period_days": days, "bookkeeping_locked_through": locked_through}, "2026-11-17")


class TestAutoLockTarget:
  def test_sets_a_first_lock_date_at_the_floor(self) -> None:
    assert target(30, None) == "2026-09-30"
    assert target(90, None) == "2026-07-31"

  def test_moves_an_earlier_lock_date_up_to_the_floor_also_one_somebody_moved_back_the_day_before(self) -> None:
    assert target(30, "2025-12-31") == "2026-09-30"
    assert target(30, "2026-09-19") == "2026-09-30"
    assert target(30, "2026-09-29") == "2026-09-30"
    assert target(90, "2024-12-31") == "2026-07-31"

  def test_leaves_a_lock_date_at_or_past_the_floor_alone_it_never_moves_back(self) -> None:
    assert target(30, "2026-09-30") is None
    assert target(30, "2026-10-31") is None
    assert target(60, "2026-10-31") is None

  def test_does_nothing_while_the_setting_is_off_or_holds_no_whole_number_of_days(self) -> None:
    assert target(None, None) is None
    assert target(0, None) is None
    assert target(-30, None) is None
    assert target(30.5, None) is None

  def test_has_nothing_to_lock_more_than_a_century_back_up_to_the_largest_number_the_column_holds(self) -> None:
    assert target(36_500, None) == "1926-11-30"
    assert target(36_501, None) is None
    assert target(2_147_483_647, None) is None
