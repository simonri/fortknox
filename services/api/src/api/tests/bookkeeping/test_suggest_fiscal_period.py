"""lib/bookkeeping/__tests__/suggest-fiscal-period.test.ts: naming, suggesting and seeding fiscal periods, and the
period a period-scoped view defaults to.

nextFiscalYearRange, scheduledFiscalYear, missingFiscalYears and fiscalYearShortName are suggest-fiscal-period.ts at
f55bc8614 (bookkeeping.delta.22): those cases read them from the module by name and are strict xfails until it lands.
"""

from typing import Any

from api.bookkeeping import suggest_fiscal_period
from api.bookkeeping.suggest_fiscal_period import (
  compute_suggested_period,
  fiscal_year_name,
  is_derived_fiscal_year_name,
  resolve_current_period_id,
  suggest_seed_date,
)
from api.tests.port_manifest import behind_pin

FY2024 = {"period_start": "2024-01-01", "period_end": "2024-12-31"}
FY2026 = {"period_start": "2026-01-01", "period_end": "2026-12-31"}

HEAD = behind_pin("files", "src/lib/bookkeeping/suggest-fiscal-period.ts", "the fiscal-year chain helpers and fiscalYearShortName")


def head(name: str) -> Any:
  """A function suggest-fiscal-period.ts gained at f55bc8614."""
  return getattr(suggest_fiscal_period, name)


# nextFiscalYearRange


@HEAD
def test_the_next_year_runs_twelve_months_from_the_day_after() -> None:
  next_fiscal_year_range = head("next_fiscal_year_range")
  assert next_fiscal_year_range("2026-12-31") == {"start": "2027-01-01", "end": "2027-12-31"}
  assert next_fiscal_year_range("2026-06-30") == {"start": "2026-07-01", "end": "2027-06-30"}


@HEAD
def test_the_next_year_follows_a_short_first_year_with_a_whole_one_the_february_of_a_leap_year_included() -> None:
  next_fiscal_year_range = head("next_fiscal_year_range")
  assert next_fiscal_year_range("2026-01-31") == {"start": "2026-02-01", "end": "2027-01-31"}
  assert next_fiscal_year_range("2027-02-28") == {"start": "2027-03-01", "end": "2028-02-29"}


# scheduledFiscalYear


@HEAD
def test_the_scheduled_year_is_the_twelve_month_year_holding_the_date() -> None:
  scheduled_fiscal_year = head("scheduled_fiscal_year")
  assert scheduled_fiscal_year("2026-03-05", 1) == {"start": "2026-01-01", "end": "2026-12-31"}
  assert scheduled_fiscal_year("2026-03-05", 7) == {"start": "2025-07-01", "end": "2026-06-30"}
  assert scheduled_fiscal_year("2026-07-01", 7) == {"start": "2026-07-01", "end": "2027-06-30"}


# missingFiscalYears


@HEAD
def test_missing_years_walks_the_chain_up_to_the_year_holding_the_date() -> None:
  assert head("missing_fiscal_years")("2028-03-10", [FY2026], 10) == [
    {"start": "2027-01-01", "end": "2027-12-31"},
    {"start": "2028-01-01", "end": "2028-12-31"},
  ]


@HEAD
def test_missing_years_stops_at_the_next_recorded_year() -> None:
  periods = [FY2024, {"period_start": "2025-07-01", "period_end": "2026-06-30"}]
  assert head("missing_fiscal_years")("2025-02-01", periods, 10) == [{"start": "2025-01-01", "end": "2025-06-30"}]


@HEAD
def test_missing_years_answers_nothing_for_a_date_further_off_than_the_limit() -> None:
  assert head("missing_fiscal_years")("2099-03-10", [FY2026], 10) == []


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


# fiscalYearShortName


@HEAD
def test_short_name_drops_the_noun_from_a_generated_name_shown_under_a_rakenskapsar_label() -> None:
  # crm#1380: the "Räkenskapsår:" line of a new verifikat read "Räkenskapsår: Räkenskapsår 2026".
  fiscal_year_short_name = head("fiscal_year_short_name")
  assert fiscal_year_short_name("Räkenskapsår 2026") == "2026"
  assert fiscal_year_short_name(fiscal_year_name("2025-07-01", "2026-06-30")) == "2025/2026"
  assert fiscal_year_short_name("  Räkenskapsår 2026  ") == "2026"


@HEAD
def test_short_name_covers_the_onboarding_first_year_and_the_year_opened_at_year_end() -> None:
  fiscal_year_short_name = head("fiscal_year_short_name")
  assert fiscal_year_short_name("Första räkenskapsåret 2026") == "2026"
  assert fiscal_year_short_name("Första räkenskapsåret 2025/2026") == "2025/2026"
  assert fiscal_year_short_name("FY 2027") == "2027"
  assert fiscal_year_short_name("FY 2026/2027") == "2026/2027"


@HEAD
def test_short_name_keeps_a_name_the_user_wrote_whole() -> None:
  fiscal_year_short_name = head("fiscal_year_short_name")
  for name in ("Räkenskapsår 2025 (förlängt)", "Räkenskapsår 2024-2025", "Första året", "Fiscal year 2025", "2025", ""):
    assert fiscal_year_short_name(name) == name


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


def test_the_backward_month_step_overflows_the_day_of_month_as_set_utc_month_does() -> None:
  """Not in the TS suite: pins the setUTCMonth/setUTCDate quirk the port reproduces (values from Node)."""
  # Backward from an earliest start of 2025-04-01: end 2025-03-31, 11 months back is 2024-04-31 -> 2024-05-01.
  assert compute_suggested_period("2024-01-01", [{"period_start": "2025-04-01", "period_end": "2026-03-31"}]) == {
    "name": "Räkenskapsår 2024/2025",
    "period_start": "2024-05-01",
    "period_end": "2025-03-31",
  }


@HEAD
def test_the_forward_year_ends_twelve_months_on_also_off_a_year_ending_mid_month() -> None:
  """Not in the TS suite: at f55bc8614 the forward end is addMonthsIso(start, 12) less a day, clamped instead of
  overflowing, where the old pin took the last day of the month before (values from Node)."""
  assert compute_suggested_period("2025-01-15", [{"period_start": "2023-03-01", "period_end": "2024-02-28"}]) == {
    "name": "Räkenskapsår 2024/2025",
    "period_start": "2024-02-29",
    "period_end": "2025-02-27",
  }
  assert compute_suggested_period("2025-08-01", [{"period_start": "2024-07-16", "period_end": "2025-07-15"}])["period_end"] == "2026-07-15"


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
