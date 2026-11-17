"""lib/bookkeeping/__tests__/suggest-fiscal-period.test.ts: naming, suggesting and seeding fiscal periods, and the
period a period-scoped view defaults to."""

from api.bookkeeping.suggest_fiscal_period import (
  compute_suggested_period,
  fiscal_year_name,
  is_derived_fiscal_year_name,
  resolve_current_period_id,
  suggest_seed_date,
)

FY2024 = {"period_start": "2024-01-01", "period_end": "2024-12-31"}
FY2026 = {"period_start": "2026-01-01", "period_end": "2026-12-31"}


# fiscalYearName


def test_names_a_calendar_year_by_its_year() -> None:
  assert fiscal_year_name("2025-01-01", "2025-12-31") == "Räkenskapsår 2025"


def test_names_a_straddling_year_by_both_years() -> None:
  assert fiscal_year_name("2024-07-01", "2025-06-30") == "Räkenskapsår 2024/2025"


def test_names_a_backfilled_first_year_that_spans_two_calendar_years_by_both_years() -> None:
  assert fiscal_year_name("2022-07-28", "2023-12-31") == "Räkenskapsår 2022/2023"


# isDerivedFiscalYearName


def test_recognises_the_names_fiscal_year_name_produces() -> None:
  assert is_derived_fiscal_year_name("Räkenskapsår 2025") is True
  assert is_derived_fiscal_year_name("Räkenskapsår 2024/2025") is True
  assert is_derived_fiscal_year_name(fiscal_year_name("2022-07-28", "2023-12-31")) is True


def test_recognises_a_derived_name_whose_years_no_longer_match_the_dates() -> None:
  # The customer row (#2286, #2287): seeded "Räkenskapsår 2027" on a 2022/2023 year.
  assert is_derived_fiscal_year_name("Räkenskapsår 2027") is True
  assert is_derived_fiscal_year_name("  Räkenskapsår 2027  ") is True


def test_leaves_hand_written_names_alone() -> None:
  assert is_derived_fiscal_year_name("Första året") is False
  assert is_derived_fiscal_year_name("Räkenskapsår 2025 (förlängt)") is False
  assert is_derived_fiscal_year_name("2025") is False
  assert is_derived_fiscal_year_name("Fiscal year 2025") is False
  assert is_derived_fiscal_year_name("") is False


# computeSuggestedPeriod


def test_suggests_a_calendar_year_around_the_entry_date_when_there_are_no_periods() -> None:
  assert compute_suggested_period("2025-06-15", []) == {"name": "Räkenskapsår 2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}


def test_suggests_a_backfill_year_before_the_earliest_period() -> None:
  assert compute_suggested_period("2025-06-15", [FY2026]) == {"name": "Räkenskapsår 2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}


def test_suggests_the_missing_year_when_the_entry_date_is_in_an_interior_gap() -> None:
  assert compute_suggested_period("2025-06-15", [FY2024, FY2026]) == {
    "name": "Räkenskapsår 2025",
    "period_start": "2025-01-01",
    "period_end": "2025-12-31",
  }


def test_caps_the_gap_suggestion_so_it_never_overlaps_the_right_neighbour() -> None:
  fy2025h2 = {"period_start": "2025-07-01", "period_end": "2025-12-31"}
  assert compute_suggested_period("2025-03-15", [FY2024, fy2025h2]) == {
    "name": "Räkenskapsår 2025",
    "period_start": "2025-01-01",
    "period_end": "2025-06-30",
  }


def test_suggests_the_next_forward_year_after_the_latest_period() -> None:
  assert compute_suggested_period("2025-06-15", [FY2024]) == {"name": "Räkenskapsår 2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}


def test_month_steps_overflow_the_day_of_month_as_set_utc_month_does() -> None:
  """Not in the TS suite: pins the setUTCMonth/setUTCDate quirks the port reproduces (values from Node)."""
  # Forward off a year ending 2024-02-28: start 2024-02-29, + 12 months is 2025-03-01, day 0 is 2025-02-28.
  assert compute_suggested_period("2025-06-15", [{"period_start": "2023-03-01", "period_end": "2024-02-28"}]) == {
    "name": "Räkenskapsår 2024/2025",
    "period_start": "2024-02-29",
    "period_end": "2025-02-28",
  }
  # A broken year starting mid-month chains to the end of the month before: 2025-07-16 .. 2026-06-30.
  assert compute_suggested_period("2025-08-01", [{"period_start": "2024-07-16", "period_end": "2025-07-15"}])["period_end"] == "2026-06-30"
  # Backward from an earliest start of 2025-04-01: end 2025-03-31, 11 months back is 2024-04-31 -> 2024-05-01.
  assert compute_suggested_period("2024-01-01", [{"period_start": "2025-04-01", "period_end": "2026-03-31"}]) == {
    "name": "Räkenskapsår 2024/2025",
    "period_start": "2024-05-01",
    "period_end": "2025-03-31",
  }


# suggestSeedDate

TODAY = "2026-06-16"


def test_seed_returns_today_when_there_are_no_periods() -> None:
  assert suggest_seed_date([], TODAY) == "2026-06-16"


def test_seed_returns_the_start_of_the_earliest_gap_when_one_exists() -> None:
  assert suggest_seed_date([FY2024, FY2026], TODAY) == "2025-01-01"


def test_seed_returns_the_day_after_the_latest_period_when_there_is_no_gap() -> None:
  fy2025 = {"period_start": "2025-01-01", "period_end": "2025-12-31"}
  assert suggest_seed_date([FY2024, fy2025], TODAY) == "2026-01-01"


def test_seed_returns_the_day_after_the_only_period_for_a_single_period() -> None:
  assert suggest_seed_date([FY2024], TODAY) == "2025-01-01"


# resolveCurrentPeriodId

P2024 = {"id": "p2024", "period_start": "2024-01-01", "period_end": "2024-12-31"}
P2025 = {"id": "p2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}
P2026 = {"id": "p2026", "period_start": "2026-01-01", "period_end": "2026-12-31"}


def test_current_period_is_none_when_there_are_no_periods() -> None:
  assert resolve_current_period_id([], "2026-06-29") is None


def test_current_period_is_the_one_that_contains_today() -> None:
  assert resolve_current_period_id([P2024, P2025, P2026], "2026-06-29") == "p2026"


def test_current_period_is_order_independent() -> None:
  assert resolve_current_period_id([P2026, P2024, P2025], "2025-03-01") == "p2025"


def test_current_period_falls_back_to_the_most_recent_started_period_in_a_gap_after_the_last_year() -> None:
  assert resolve_current_period_id([P2024, P2025, P2026], "2027-02-15") == "p2026"


def test_current_period_falls_back_to_the_earliest_period_when_every_period_is_upcoming() -> None:
  assert resolve_current_period_id([P2025, P2026], "2024-06-01") == "p2025"
