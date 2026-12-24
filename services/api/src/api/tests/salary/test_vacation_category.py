"""Port of src/lib/salary/__tests__/vacation-category.test.ts (21 cases): line validation, the as-of default and the
category split the ledger recomputes from booked runs."""

from dataclasses import asdict
from typing import Any

from api.salary.vacation_category import (
  VACATION_CATEGORY_VALIDATION_MESSAGE,
  VACATION_SAVED_YEAR_VALIDATION_MESSAGE,
  day_before,
  effective_vacation_as_of_date,
  remaining_saved_days,
  split_vacation_taken,
  sum_days,
  validate_vacation_category_line,
)


def _split(runs: list[dict[str, Any]], seed: dict[str, Any], fallback: str) -> dict[str, Any]:
  """splitVacationTaken's result with the TS's keys."""
  split = asdict(split_vacation_taken(runs, seed, fallback))
  return {"paid": split["paid"], "unpaid": split["unpaid"], "advance": split["advance"], "savedByYear": split["saved_by_year"]}


def vacation(quantity: float, category: str | None = None, saved_year: str | None = None) -> dict[str, Any]:
  return {"item_type": "vacation", "quantity": quantity, "vacation_category": category, "vacation_saved_year": saved_year}


class TestValidateVacationCategoryLine:
  def test_accepts_a_line_without_a_category_on_any_type(self) -> None:
    assert validate_vacation_category_line({"item_type": "bonus"}) is None
    assert validate_vacation_category_line({"item_type": "vacation", "vacation_category": None}) is None

  def test_accepts_every_category_on_a_vacation_line(self) -> None:
    for category in ("paid", "extra_paid", "saved", "unpaid", "advance"):
      assert validate_vacation_category_line({"item_type": "vacation", "vacation_category": category}) is None

  def test_refuses_a_category_on_a_non_vacation_line_and_an_unknown_category(self) -> None:
    assert validate_vacation_category_line({"item_type": "bonus", "vacation_category": "paid"}) == VACATION_CATEGORY_VALIDATION_MESSAGE
    assert validate_vacation_category_line({"item_type": "vacation", "vacation_category": "sparad"}) == VACATION_CATEGORY_VALIDATION_MESSAGE

  def test_ties_the_saved_year_to_category_saved_and_a_four_digit_year(self) -> None:
    assert validate_vacation_category_line({"item_type": "vacation", "vacation_category": "saved", "vacation_saved_year": "2025"}) is None
    assert (
      validate_vacation_category_line({"item_type": "vacation", "vacation_category": "paid", "vacation_saved_year": "2025"})
      == VACATION_SAVED_YEAR_VALIDATION_MESSAGE
    )
    assert validate_vacation_category_line({"item_type": "vacation", "vacation_saved_year": "2025"}) == VACATION_SAVED_YEAR_VALIDATION_MESSAGE
    assert (
      validate_vacation_category_line({"item_type": "vacation", "vacation_category": "saved", "vacation_saved_year": "25"})
      == VACATION_SAVED_YEAR_VALIDATION_MESSAGE
    )


class TestEffectiveVacationAsOfDate:
  def test_defaults_to_the_day_before_cutover_across_a_month_and_a_year_boundary(self) -> None:
    assert day_before("2026-09-01") == "2026-08-31"
    assert day_before("2026-01-01") == "2025-12-31"
    assert effective_vacation_as_of_date({"cutover_date": "2026-09-01"}) == "2026-08-31"
    assert effective_vacation_as_of_date({"cutover_date": "2026-09-01", "vacation_as_of_date": None}) == "2026-08-31"

  def test_honours_an_explicit_as_of_date(self) -> None:
    assert effective_vacation_as_of_date({"cutover_date": "2026-09-01", "vacation_as_of_date": "2026-07-31"}) == "2026-07-31"


class TestSplitVacationTaken:
  def test_contributes_exactly_vacation_days_taken_for_runs_without_lines_or_categories(self) -> None:
    split = _split(
      [
        {"vacation_days_taken": 3},
        {"vacation_days_taken": 2, "line_items": None},
        {"vacation_days_taken": 1.5, "line_items": [vacation(1.5)]},
        {"vacation_days_taken": 1, "line_items": [vacation(1, "paid")]},
      ],
      {"2025": 5},
      "2025",
    )
    assert split == {"paid": 7.5, "unpaid": 0, "advance": 0, "savedByYear": {}}

  def test_keeps_extra_paid_in_the_paid_pool(self) -> None:
    split = _split([{"vacation_days_taken": 4, "line_items": [vacation(3), vacation(1, "extra_paid")]}], {}, "2025")
    assert split["paid"] == 4

  def test_routes_unpaid_and_advance_days_to_their_own_pools(self) -> None:
    split = _split([{"vacation_days_taken": 6, "line_items": [vacation(2), vacation(3, "unpaid"), vacation(1, "advance")]}], {}, "2025")
    assert split == {"paid": 2, "unpaid": 3, "advance": 1, "savedByYear": {}}

  def test_consumes_the_named_saved_year(self) -> None:
    split = _split([{"vacation_days_taken": 2, "line_items": [vacation(2, "saved", "2024")]}], {"2023": 1, "2024": 5}, "2025")
    assert split["paid"] == 0
    assert split["savedByYear"] == {"2024": 2}

  def test_takes_the_oldest_saved_year_first_when_no_year_is_named_then_the_next(self) -> None:
    split = _split(
      [
        {"vacation_days_taken": 2, "line_items": [vacation(2, "saved")]},
        {"vacation_days_taken": 3, "line_items": [vacation(3, "saved")]},
      ],
      {"2025": 4, "2023": 1, "2024": 2},
      "2025",
    )
    # 2023 (1) first, then 2024 (2), then 2025 (2 of 4).
    assert split["savedByYear"] == {"2023": 1, "2024": 2, "2025": 2}

  def test_never_drops_consumption_beyond_the_seed_it_lands_on_the_oldest_year_or_the_fallback(self) -> None:
    overdrawn = _split([{"vacation_days_taken": 3, "line_items": [vacation(3, "saved")]}], {"2024": 1}, "2025")
    assert overdrawn["savedByYear"] == {"2024": 3}

    unseeded = _split([{"vacation_days_taken": 1, "line_items": [vacation(1, "saved")]}], {}, "2025")
    assert unseeded["savedByYear"] == {"2025": 1}

  def test_allocates_unnamed_saved_days_after_the_named_years_whatever_order_the_lines_arrive_in(self) -> None:
    # Named 2023 x 3 leaves one 2023 day; the unnamed 2 then take that day and one from 2024.
    seed = {"2023": 4, "2024": 5}
    named_first = _split([{"vacation_days_taken": 5, "line_items": [vacation(3, "saved", "2023"), vacation(2, "saved")]}], seed, "2022")
    unnamed_first = _split([{"vacation_days_taken": 5, "line_items": [vacation(2, "saved"), vacation(3, "saved", "2023")]}], seed, "2022")
    assert named_first["savedByYear"] == {"2023": 4, "2024": 1}
    assert unnamed_first == named_first

  def test_never_lets_a_categorized_total_push_the_paid_share_below_zero(self) -> None:
    # vacation_days_taken stale relative to the lines: the paid share clamps.
    split = _split([{"vacation_days_taken": 1, "line_items": [vacation(2, "unpaid")]}], {}, "2025")
    assert split["paid"] == 0
    assert split["unpaid"] == 2


class TestSplitVacationTakenShortWeek:
  """A short week (Semesterlagen 12 a §): days off count as paid days at the run's factor."""

  def test_uses_up_all_25_paid_days_with_20_days_off_at_four_days_a_week(self) -> None:
    split = _split(
      [
        {"vacation_days_taken": 15, "vacation_paid_days_per_day_off": 1.25, "line_items": [vacation(15)]},
        {"vacation_days_taken": 5, "vacation_paid_days_per_day_off": 1.25, "line_items": [vacation(5)]},
      ],
      {},
      "2025",
    )
    assert split == {"paid": 25, "unpaid": 0, "advance": 0, "savedByYear": {}}

  def test_converts_every_pool_saved_days_included_at_the_factor_of_the_run_that_booked_them(self) -> None:
    split = _split(
      [
        {
          "vacation_days_taken": 8,
          "vacation_paid_days_per_day_off": 1.25,
          "line_items": [vacation(4), vacation(2, "saved", "2024"), vacation(1, "unpaid"), vacation(1, "advance")],
        }
      ],
      {"2024": 5},
      "2025",
    )
    assert split == {"paid": 5, "unpaid": 1.25, "advance": 1.25, "savedByYear": {"2024": 2.5}}

  def test_keeps_each_run_at_its_own_factor_when_the_schedule_changed_between_runs(self) -> None:
    # Ten days off on a five-day week, then twelve on a four-day week.
    split = _split(
      [
        {"vacation_days_taken": 10, "vacation_paid_days_per_day_off": 1, "line_items": [vacation(10)]},
        {"vacation_days_taken": 12, "vacation_paid_days_per_day_off": 1.25, "line_items": [vacation(12)]},
      ],
      {},
      "2025",
    )
    assert split["paid"] == 25

  def test_counts_a_row_without_a_factor_one_for_one(self) -> None:
    split = _split(
      [
        {"vacation_days_taken": 3, "vacation_paid_days_per_day_off": None, "line_items": [vacation(3)]},
        {"vacation_days_taken": 2, "line_items": [vacation(2)]},
      ],
      {},
      "2025",
    )
    assert split["paid"] == 5

  def test_sums_single_days_off_at_an_uneven_factor_back_to_the_year(self) -> None:
    # 3.5 days a week: 18 days off.
    runs = [{"vacation_days_taken": 1, "vacation_paid_days_per_day_off": 25 / 18, "line_items": [vacation(1)]} for _ in range(18)]
    split = _split(runs, {}, "2025")
    assert abs(split["paid"] - 25) < 0.001


class TestRemainingSavedDaysAndSumDays:
  def test_returns_the_seed_unchanged_when_nothing_was_consumed(self) -> None:
    assert remaining_saved_days({"2024": 2, "2025": 5}, {}) == {"2024": 2, "2025": 5}
    assert remaining_saved_days({"2024": 2}, None) == {"2024": 2}
    assert remaining_saved_days(None, None) == {}

  def test_subtracts_per_year_and_surfaces_an_unseeded_year_as_negative(self) -> None:
    assert remaining_saved_days({"2024": 2, "2025": 5}, {"2024": 2, "2025": 1.5}) == {"2024": 0, "2025": 3.5}
    assert remaining_saved_days({"2025": 5}, {"2023": 1}) == {"2025": 5, "2023": -1}
    assert sum_days({"2024": 0, "2025": 3.5}) == 3.5
