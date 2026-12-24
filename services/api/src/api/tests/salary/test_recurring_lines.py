"""Port of src/lib/salary/__tests__/recurring-lines.test.ts (9 cases) at f55bc8614: the types an employee recurring
line may carry, the flags the derived line gets from its type, and the amount rule."""

import math

from api.common.api_schemas.salary import CreateEmployeeRecurringLineSchema
from api.salary.line_item_roles import payslip_line_flags
from api.salary.recurring_lines import RECURRING_LINE_AMOUNT_SIGN_MESSAGE, RECURRING_LINE_ITEM_TYPES, RECURRING_LINE_LABELS, validate_recurring_line_amount
from api.salary.text_rows import TEXT_ROW_AMOUNT_MESSAGE


class TestTheFlagsOfARecurringLine:
  def test_marks_gross_deductions_as_taxable_avgift_basis_gross_deductions(self) -> None:
    for t in ("gross_deduction_pension", "gross_deduction_other"):
      assert payslip_line_flags(t) == {
        "is_taxable": True,
        "is_avgift_basis": True,
        "is_vacation_basis": False,
        "is_gross_deduction": True,
        "is_net_deduction": False,
      }

  def test_marks_net_deductions_as_after_tax_only(self) -> None:
    for t in ("net_deduction_union", "net_deduction_benefit_payment", "net_deduction_other"):
      assert payslip_line_flags(t) == {
        "is_taxable": False,
        "is_avgift_basis": False,
        "is_vacation_basis": False,
        "is_gross_deduction": False,
        "is_net_deduction": True,
      }

  def test_every_money_type_is_a_deduction_with_exactly_one_deduction_flag_set(self) -> None:
    # 'other' (recurring addition) is deliberately absent: proration, absence, sjuklön and the OB rate read only
    # monthly_salary, see recurring_lines.py.
    assert "other" not in RECURRING_LINE_ITEM_TYPES
    for t in (t for t in RECURRING_LINE_ITEM_TYPES if t != "text"):
      flags = payslip_line_flags(t)
      assert (flags["is_gross_deduction"] and flags["is_net_deduction"]) is False
      assert (flags["is_gross_deduction"] or flags["is_net_deduction"]) is True

  def test_a_text_row_carries_no_flag_at_all(self) -> None:
    flags = payslip_line_flags("text")
    assert set(flags) == {"is_taxable", "is_avgift_basis", "is_vacation_basis", "is_gross_deduction", "is_net_deduction"}
    assert not any(flags.values())

  def test_the_schema_and_the_labels_hold_the_one_type_list(self) -> None:
    accepted = CreateEmployeeRecurringLineSchema.model_json_schema()
    enum = accepted["properties"]["item_type"]
    if "$ref" in enum:
      enum = accepted["$defs"][enum["$ref"].rsplit("/", 1)[-1]]
    assert enum["enum"] == list(RECURRING_LINE_ITEM_TYPES)
    assert sorted(RECURRING_LINE_LABELS) == sorted(t for t in RECURRING_LINE_ITEM_TYPES if t != "text")


class TestValidateRecurringLineAmount:
  def test_requires_deductions_to_be_negative(self) -> None:
    assert validate_recurring_line_amount("gross_deduction_other", -670.17) is None
    assert validate_recurring_line_amount("gross_deduction_other", 670.17) == RECURRING_LINE_AMOUNT_SIGN_MESSAGE
    assert validate_recurring_line_amount("net_deduction_union", -100) is None
    assert validate_recurring_line_amount("net_deduction_union", 100) == RECURRING_LINE_AMOUNT_SIGN_MESSAGE

  def test_never_accepts_zero_positive_or_non_finite_amounts(self) -> None:
    assert validate_recurring_line_amount("gross_deduction_other", 0) == RECURRING_LINE_AMOUNT_SIGN_MESSAGE
    assert validate_recurring_line_amount("net_deduction_other", math.nan) == RECURRING_LINE_AMOUNT_SIGN_MESSAGE
    assert validate_recurring_line_amount("gross_deduction_pension", math.inf) == RECURRING_LINE_AMOUNT_SIGN_MESSAGE


class TestValidateRecurringLineAmountOnATextRow:
  def test_accepts_no_amount_or_0_refuses_any_other_amount(self) -> None:
    assert validate_recurring_line_amount("text", None) is None
    assert validate_recurring_line_amount("text", 0) is None
    assert validate_recurring_line_amount("text", -100) == TEXT_ROW_AMOUNT_MESSAGE
    assert validate_recurring_line_amount("text", 100) == TEXT_ROW_AMOUNT_MESSAGE

  def test_a_deduction_still_needs_an_amount(self) -> None:
    assert validate_recurring_line_amount("net_deduction_union", None) == RECURRING_LINE_AMOUNT_SIGN_MESSAGE
