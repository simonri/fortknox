"""Recurring payslip lines (återkommande rader): the types an employee register row may carry and their amount rule
(port of src/lib/salary/recurring-lines.ts, ported early by salary.api.01). A derived row's flags come from its type
(api.salary.line_item_roles).

Recurring additions ('other', a "Personligt tillägg" next to Grundlön) are deliberately not supported: proration for a
partial month, absence deductions, sjuklön, semestertillägg and the OB hourly rate read only monthly_salary, so a
standing tillägg would be paid in full through sick leave. A standing raise belongs on monthly_salary; a text row can
explain how it is built up. Nor is a standing repayment: every row with money is a deduction, so its amount is negative.
"""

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

type RecurringLineItemType = Literal[
  "gross_deduction_pension", "gross_deduction_other", "net_deduction_union", "net_deduction_benefit_payment", "net_deduction_other", "text"
]


# Swedish default description per type, written to the row when the user leaves the description empty. A text row has
# no default: its words are the whole row.
RECURRING_LINE_LABELS: dict[str, str] = {
  "gross_deduction_pension": "Bruttolöneavdrag pension (löneväxling)",
  "gross_deduction_other": "Bruttolöneavdrag",
  "net_deduction_union": "Fackavgift",
  "net_deduction_benefit_payment": "Nettolöneavdrag förmån",
  "net_deduction_other": "Nettolöneavdrag",
}

RECURRING_LINE_AMOUNT_SIGN_MESSAGE = "Återkommande rader är avdrag och måste ha negativt belopp."


def validate_recurring_line_amount(item_type: str, amount: float | Decimal | None) -> str | None:
  """A text row has no amount (0 or omitted); every other type is a deduction: a finite negative number."""
  if item_type == TEXT_ROW_ITEM_TYPE:
    return None if (amount if amount is not None else 0) == 0 else TEXT_ROW_AMOUNT_MESSAGE
  if not isinstance(amount, int | float | Decimal) or isinstance(amount, bool) or not math.isfinite(amount) or amount >= 0:
    return RECURRING_LINE_AMOUNT_SIGN_MESSAGE
  return None
