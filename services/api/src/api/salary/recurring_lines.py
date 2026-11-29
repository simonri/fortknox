"""Recurring payslip lines (återkommande rader): the deduction types an employee register row may carry and the flags
the engine stamps on the derived line (port of src/lib/salary/recurring-lines.ts, ported early by salary.api.01)."""

import math
from typing import Literal

RECURRING_LINE_ITEM_TYPES = (
  "gross_deduction_pension",
  "gross_deduction_other",
  "net_deduction_union",
  "net_deduction_benefit_payment",
  "net_deduction_other",
)

type RecurringLineItemType = Literal[
  "gross_deduction_pension", "gross_deduction_other", "net_deduction_union", "net_deduction_benefit_payment", "net_deduction_other"
]


def recurring_line_flags(item_type: str) -> dict[str, bool]:
  if item_type in ("gross_deduction_pension", "gross_deduction_other"):
    return {"is_taxable": True, "is_avgift_basis": True, "is_vacation_basis": False, "is_gross_deduction": True, "is_net_deduction": False}
  return {"is_taxable": False, "is_avgift_basis": False, "is_vacation_basis": False, "is_gross_deduction": False, "is_net_deduction": True}


RECURRING_LINE_AMOUNT_SIGN_MESSAGE = "Återkommande rader är avdrag och måste ha negativt belopp."


def validate_recurring_line_amount(item_type: str, amount: float) -> str | None:
  """Every supported type is a deduction: the amount must be a finite negative number."""
  del item_type  # kept for call-site shape
  if not math.isfinite(amount) or amount >= 0:
    return RECURRING_LINE_AMOUNT_SIGN_MESSAGE
  return None
