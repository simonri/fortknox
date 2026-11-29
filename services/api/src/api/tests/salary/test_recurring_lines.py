"""Port of src/lib/salary/__tests__/recurring-lines.test.ts (5 cases): the deduction types an employee recurring line
may carry, the flags the engine stamps on the derived line, and the amount sign rule."""

import math

from api.salary.recurring_lines import RECURRING_LINE_AMOUNT_SIGN_MESSAGE, RECURRING_LINE_ITEM_TYPES, recurring_line_flags, validate_recurring_line_amount


class TestRecurringLineFlags:
  def test_marks_gross_deductions_as_taxable_avgift_basis_gross_deductions(self) -> None:
    for t in ("gross_deduction_pension", "gross_deduction_other"):
      assert recurring_line_flags(t) == {
        "is_taxable": True,
        "is_avgift_basis": True,
        "is_vacation_basis": False,
        "is_gross_deduction": True,
        "is_net_deduction": False,
      }

  def test_marks_net_deductions_as_after_tax_only(self) -> None:
    for t in ("net_deduction_union", "net_deduction_benefit_payment", "net_deduction_other"):
      assert recurring_line_flags(t) == {
        "is_taxable": False,
        "is_avgift_basis": False,
        "is_vacation_basis": False,
        "is_gross_deduction": False,
        "is_net_deduction": True,
      }

  def test_every_supported_type_is_a_deduction_with_exactly_one_deduction_flag_set(self) -> None:
    # 'other' (recurring addition) is deliberately absent: the engine does not treat generic taxable rows as additions.
    assert "other" not in RECURRING_LINE_ITEM_TYPES
    for t in RECURRING_LINE_ITEM_TYPES:
      flags = recurring_line_flags(t)
      assert (flags["is_gross_deduction"] and flags["is_net_deduction"]) is False
      assert (flags["is_gross_deduction"] or flags["is_net_deduction"]) is True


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
