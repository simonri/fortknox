"""Port of src/lib/salary/__tests__/calculation-state.test.ts (9 cases)."""

import pytest
from api.salary.calculation_state import roster_rows_without_calculation, run_calculation_state

PARAMS = {"configYear": 2026, "avgifterTotal": 0.3142}
BREAKDOWN = {"steps": [{"label": "Bruttolön", "formula": "45556", "output": 45556}]}
CALCULATED = {"calculation_breakdown": BREAKDOWN}
CLEARED = {"calculation_breakdown": None}


def state(status: str, params: dict[str, object] | None, roster: list[dict[str, object]]) -> str:
  return run_calculation_state({"status": status, "calculation_params": params}, roster)


class TestRunCalculationState:
  def test_is_not_calculated_before_the_first_calculation_froze_its_snapshot(self) -> None:
    assert state("draft", None, []) == "not_calculated"
    assert state("draft", None, [CLEARED]) == "not_calculated"

  def test_is_current_when_every_roster_row_carries_a_breakdown(self) -> None:
    assert state("draft", PARAMS, [CALCULATED, CALCULATED]) == "current"
    assert state("review", PARAMS, [CALCULATED, CALCULATED]) == "current"

  def test_is_current_for_a_calculated_empty_roster(self) -> None:
    assert state("draft", PARAMS, []) == "current"

  def test_is_stale_after_a_payment_date_change_cleared_the_breakdowns_but_kept_the_snapshot(self) -> None:
    assert state("draft", PARAMS, [CLEARED]) == "stale"

  def test_is_stale_when_one_employee_was_added_or_edited_after_the_calculation(self) -> None:
    assert state("draft", PARAMS, [CALCULATED, CLEARED]) == "stale"

  def test_is_stale_for_a_run_that_reached_review_with_a_cleared_breakdown(self) -> None:
    assert state("review", PARAMS, [CLEARED]) == "stale"

  def test_treats_a_missing_breakdown_key_like_a_cleared_one(self) -> None:
    assert state("draft", PARAMS, [{}]) == "stale"

  @pytest.mark.parametrize("status", ["approved", "paid", "booked", "corrected"])
  def test_never_calls_an_approved_paid_or_booked_run_stale(self, status: str) -> None:
    assert state(status, PARAMS, [CLEARED]) == "current"


class TestRosterRowsWithoutCalculation:
  def test_returns_exactly_the_rows_without_a_breakdown_keeping_their_other_fields(self) -> None:
    rows = [{"id": "a", **CALCULATED}, {"id": "b", **CLEARED}, {"id": "c"}]
    assert [row["id"] for row in roster_rows_without_calculation(rows)] == ["b", "c"]
