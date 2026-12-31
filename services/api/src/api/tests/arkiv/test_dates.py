"""Port of src/lib/arkiv/agreements/__tests__/dates.test.ts."""

from api.arkiv.agreements.dates import monthly_series
from api.common.dates import add_days_iso, add_months_iso, days_between_iso


def test_adds_months_on_the_same_day_and_clamps_to_the_end_of_a_shorter_month() -> None:
  assert add_months_iso("2026-01-31", 1) == "2026-02-28"
  assert add_months_iso("2026-01-15", 12) == "2027-01-15"
  assert add_months_iso("2026-03-31", -1) == "2026-02-28"
  assert add_months_iso("2028-01-31", 1) == "2028-02-29"


def test_adds_days_and_measures_distances_in_whole_days() -> None:
  assert add_days_iso("2026-12-31", 1) == "2027-01-01"
  assert days_between_iso("2026-09-01", "2026-09-15") == 14
  assert days_between_iso("2026-09-15", "2026-09-01") == -14


def test_builds_a_series_inside_the_window_stopping_at_the_end_date() -> None:
  assert monthly_series("2026-01-05", 1, from_="2026-03-01", to="2026-06-30") == ["2026-03-05", "2026-04-05", "2026-05-05", "2026-06-05"]
  assert monthly_series("2026-01-05", 3, from_="2026-01-01", to="2027-01-01", end="2026-08-01") == ["2026-01-05", "2026-04-05", "2026-07-05"]
  assert monthly_series("2027-01-05", 1, from_="2026-01-01", to="2026-12-31") == []
