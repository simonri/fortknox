"""Port of src/lib/salary/__tests__/calculated-line-items.test.ts (4 cases): which payslip lines the calculation owns.
The line commands refuse hand edits to exactly these, and run-calculation reads every other line as manual (#3185)."""

from api.salary.calculated_line_items import (
  DERIVED_ABSENCE_TYPES,
  DERIVED_PREMIUM_TYPES,
  VACATION_COMPENSATION_SOURCE,
  is_calculated_line,
  is_calculated_line_type,
)


class TestIsCalculatedLineType:
  def test_covers_every_absence_and_shift_premium_type_the_calculation_derives(self) -> None:
    for item_type in [*DERIVED_ABSENCE_TYPES, *DERIVED_PREMIUM_TYPES]:
      assert is_calculated_line_type(item_type) is True, item_type

  def test_leaves_the_types_a_person_enters_by_hand_alone(self) -> None:
    for item_type in ["overtime", "other", "bonus", "commission", "semesterersattning", "vacation", "correction"]:
      assert is_calculated_line_type(item_type) is False, item_type


class TestIsCalculatedLine:
  def test_is_true_for_a_derived_type_a_forman_row_a_recurring_line_row_the_engine_semesterersattning_and_oresavrundning(self) -> None:
    assert is_calculated_line({"item_type": "ob_weekend"}) is True
    assert is_calculated_line({"item_type": "benefit_car", "source_benefit_id": "b-1"}) is True
    assert is_calculated_line({"item_type": "net_deduction_union", "source_recurring_line_id": "r-1"}) is True
    assert is_calculated_line({"item_type": "semesterersattning", "calculation_source": VACATION_COMPENSATION_SOURCE}) is True
    assert is_calculated_line({"item_type": "oresavrundning"}) is True

  def test_is_false_for_a_manual_line_including_a_hand_entered_semesterersattning(self) -> None:
    assert is_calculated_line({"item_type": "bonus"}) is False
    assert is_calculated_line({"item_type": "overtime", "source_benefit_id": None, "source_recurring_line_id": None}) is False
    assert is_calculated_line({"item_type": "semesterersattning", "calculation_source": None}) is False
