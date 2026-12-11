"""Recurring payslip lines (återkommande rader): the deduction types an employee register row may carry and the flags
the engine stamps on the derived line (port of src/lib/salary/recurring-lines.ts, ported early by salary.api.01)."""

import math
from decimal import Decimal
from typing import Literal

from api.salary.text_rows import TEXT_ROW_AMOUNT_MESSAGE, TEXT_ROW_ITEM_TYPE

RECURRING_LINE_ITEM_TYPES = (
  "gross_deduction_pension",
  "gross_deduction_other",
  "net_deduction_union",
  "net_deduction_benefit_payment",
  "net_deduction_other",
  "text",
)

# 'text' and the text-row amount rule are the f55bc8614 pin's, ported early by platform.delta.03 for
# lib/api/schemas.ts (RecurringLineItemTypeSchema and its amount refinement).
type RecurringLineItemType = Literal[
  "gross_deduction_pension", "gross_deduction_other", "net_deduction_union", "net_deduction_benefit_payment", "net_deduction_other", "text"
]


def recurring_line_flags(item_type: str) -> dict[str, bool]:
  if item_type in ("gross_deduction_pension", "gross_deduction_other"):
    return {"is_taxable": True, "is_avgift_basis": True, "is_vacation_basis": False, "is_gross_deduction": True, "is_net_deduction": False}
  return {"is_taxable": False, "is_avgift_basis": False, "is_vacation_basis": False, "is_gross_deduction": False, "is_net_deduction": True}


RECURRING_LINE_AMOUNT_SIGN_MESSAGE = "Återkommande rader är avdrag och måste ha negativt belopp."


def validate_recurring_line_amount(item_type: str, amount: float | Decimal | None) -> str | None:
  """A text row has no amount (0 or omitted); every other type is a deduction: a finite negative number."""
  if item_type == TEXT_ROW_ITEM_TYPE:
    return None if (amount if amount is not None else 0) == 0 else TEXT_ROW_AMOUNT_MESSAGE
  if not isinstance(amount, int | float | Decimal) or isinstance(amount, bool) or not math.isfinite(amount) or amount >= 0:
    return RECURRING_LINE_AMOUNT_SIGN_MESSAGE
  return None
