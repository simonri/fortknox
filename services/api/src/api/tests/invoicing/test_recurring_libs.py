"""Ports of src/lib/invoices/__tests__/recurring-placeholders.test.ts (7 cases) and recurring-run-date.test.ts (11
cases): the pure helpers behind the recurring schedules (api.invoices.recurring_placeholders, recurring_run_date)."""

from api.invoices.recurring_placeholders import (
  RECURRING_PLACEHOLDER_KEYS,
  advance_period_start,
  apply_recurring_placeholders,
  build_recurring_placeholder_values,
  mentions_period_placeholder,
  period_end_inclusive,
  period_placeholder_problem,
)
from api.invoices.recurring_run_date import align_run_date_to_day, project_run_dates, run_date_matches_day_of_month

# ── recurring-placeholders.test.ts ───────────────────────────────────────────────────────────────────────────────


class TestRecurringPlaceholders:
  def test_resolves_month_and_year_from_the_run_date_in_the_customer_language(self) -> None:
    sv = build_recurring_placeholder_values(run_date="2026-12-15", period_start=None, interval_months=1, lang="sv")
    assert {k: sv[k] for k in ("månad", "nästa månad", "föregående månad", "år")} == {
      "månad": "december",
      "nästa månad": "januari",
      "föregående månad": "november",
      "år": "2026",
    }
    en = build_recurring_placeholder_values(run_date="2026-01-01", period_start=None, interval_months=1, lang="en")
    assert {k: en[k] for k in ("månad", "nästa månad", "föregående månad")} == {"månad": "January", "nästa månad": "February", "föregående månad": "December"}

  def test_substitutes_the_user_example_and_leaves_unknown_keys_and_case_alone(self) -> None:
    values = build_recurring_placeholder_values(run_date="2026-10-05", period_start=None, interval_months=1, lang="sv")
    assert apply_recurring_placeholders("Fakturan avser {månad} och {nästa månad}.", values) == "Fakturan avser oktober och november."
    assert apply_recurring_placeholders("{Månad} {ÅR} { nästa månad } {okänd}", values) == "oktober 2026 november {okänd}"
    # null and undefined both pass through: Python has one absent value.
    assert apply_recurring_placeholders(None, values) is None

  def test_renders_the_period_from_period_start_and_the_interval(self) -> None:
    values = build_recurring_placeholder_values(run_date="2026-10-01", period_start="2026-10-01", interval_months=12, lang="sv")
    assert (
      apply_recurring_placeholders("Fakturaperioden avser {periodstart} - {periodslut} (nästa: {nästa periodstart})", values)
      == "Fakturaperioden avser 2026-10-01 - 2027-09-30 (nästa: 2027-10-01)"
    )

  def test_leaves_the_period_keys_untouched_when_the_schedule_has_no_period(self) -> None:
    values = build_recurring_placeholder_values(run_date="2026-10-01", period_start=None, interval_months=1, lang="sv")
    assert apply_recurring_placeholders("{periodstart}", values) == "{periodstart}"

  def test_advances_the_period_on_the_month_grid_and_clamps_the_day(self) -> None:
    assert advance_period_start("2026-10-01", 1) == "2026-11-01"
    assert advance_period_start("2026-10-01", 12) == "2027-10-01"
    assert advance_period_start("2026-01-31", 1) == "2026-02-28"
    assert advance_period_start("2026-11-30", 3) == "2027-02-28"
    assert period_end_inclusive("2026-02-01", 1) == "2026-02-28"
    assert period_end_inclusive("2026-01-15", 1) == "2026-02-14"

  def test_detects_period_placeholders_regardless_of_spacing_and_case(self) -> None:
    assert mentions_period_placeholder(["Period: {periodstart}"]) is True
    assert mentions_period_placeholder(["{ Nästa   Periodstart }"]) is True
    assert mentions_period_placeholder(["{månad} {år}", None, None]) is False
    problem = period_placeholder_problem(notes="{periodslut}", item_descriptions=[], period_start=None)
    assert problem is not None and "Periodstart" in problem
    assert period_placeholder_problem(notes="{periodslut}", item_descriptions=[], period_start="2026-01-01") is None
    assert period_placeholder_problem(notes=None, item_descriptions=["{periodstart}"], period_start="") is not None

  def test_exposes_every_key_the_dialog_legend_prints(self) -> None:
    values = build_recurring_placeholder_values(run_date="2026-03-01", period_start="2026-03-01", interval_months=1, lang="sv")
    for key in RECURRING_PLACEHOLDER_KEYS:
      assert values.get(key) is not None


# ── recurring-run-date.test.ts ───────────────────────────────────────────────────────────────────────────────────


class TestRunDateMatchesDayOfMonth:
  def test_accepts_a_date_on_the_exact_day(self) -> None:
    assert run_date_matches_day_of_month("2027-02-15", 15) is True

  def test_accepts_the_clamped_last_day_in_a_shorter_month(self) -> None:
    assert run_date_matches_day_of_month("2027-02-28", 31) is True
    assert run_date_matches_day_of_month("2028-02-29", 31) is True
    assert run_date_matches_day_of_month("2027-04-30", 31) is True

  def test_rejects_a_day_that_is_not_where_day_of_month_lands(self) -> None:
    assert run_date_matches_day_of_month("2027-02-14", 15) is False
    assert run_date_matches_day_of_month("2027-03-30", 31) is False
    # 28 is not the clamp of 31 in a 31-day month.
    assert run_date_matches_day_of_month("2027-01-28", 31) is False

  def test_rejects_malformed_or_calendar_invalid_dates(self) -> None:
    assert run_date_matches_day_of_month("2027-2-15", 15) is False
    assert run_date_matches_day_of_month("2027-13-15", 15) is False
    assert run_date_matches_day_of_month("2027-02-31", 31) is False
    assert run_date_matches_day_of_month("", 15) is False


class TestAlignRunDateToDay:
  def test_moves_the_day_within_the_same_month(self) -> None:
    assert align_run_date_to_day("2027-02-15", 20) == "2027-02-20"

  def test_clamps_to_the_last_day_of_the_month(self) -> None:
    assert align_run_date_to_day("2027-02-15", 31) == "2027-02-28"

  def test_returns_the_input_unchanged_when_it_is_not_a_date(self) -> None:
    assert align_run_date_to_day("", 20) == ""
    assert align_run_date_to_day("nope", 20) == "nope"


class TestProjectRunDates:
  def test_projects_a_yearly_schedule_on_its_february_phase(self) -> None:
    assert project_run_dates("2027-02-15", 15, 12, 3) == ["2027-02-15", "2028-02-15", "2029-02-15"]

  def test_projects_a_quarterly_schedule_and_clamps_day_31(self) -> None:
    assert project_run_dates("2027-02-28", 31, 3, 4) == ["2027-02-28", "2027-05-31", "2027-08-31", "2027-11-30"]

  def test_rolls_over_the_year_boundary_for_a_monthly_schedule(self) -> None:
    assert project_run_dates("2027-11-05", 5, 1, 3) == ["2027-11-05", "2027-12-05", "2028-01-05"]

  def test_returns_an_empty_list_for_an_unparseable_first_date(self) -> None:
    assert project_run_dates("", 15, 12, 3) == []
