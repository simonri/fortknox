"""Amounts for invoice reminders; port of src/lib/email/reminder-templates.ts.

The automatic reminder sender, its cron and its email templates were removed (Plan 2 step 18); what stays is the amount
split the public reminder action page shows for reminders already sent. Amounts are JS numbers in the TS: sums and the
`Math.round(x * 100) / 100` idiom are evaluated on doubles (api.money.js_round2) and returned as Decimal.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.money import js_round2, to_double

# The lagstadgad påminnelseavgift is a Swedish-krona statute: Lag (1981:739) om ersättning för inkassokostnader
# m.m. 2 §, with the amount fixed at 60 kr by förordning (1981:1057) 1 §. There is no conversion rule for a
# foreign-currency claim, and the reminder sender booked the fee 1510/3990 in SEK regardless of the invoice currency.
# So the fee is always quoted in SEK: rendering "60" with the invoice's currency code would demand roughly ten times
# the statutory amount from a EUR customer and would not match the receivable in the books.
REMINDER_FEE_CURRENCY = "SEK"


@dataclass(frozen=True, slots=True)
class ReminderAmounts:
  # Invoice currency (uppercased ISO code). Carries the invoice total + interest.
  currency: str
  # invoice total + dröjsmålsränta, plus the fee only when the invoice is itself in SEK.
  total_due: Decimal
  # The påminnelseavgift in SEK when the invoice is in another currency, so it has to be demanded alongside rather
  # than inside total_due. 0 when the fee is already folded into total_due.
  fee_due_separately: Decimal


def calculate_reminder_amounts(*, invoice_total: Any, interest_amount: Any, reminder_fee: Any, currency: str | None = None) -> ReminderAmounts:
  """Split the amount to pay per currency. Never returns a single scalar that mixes a foreign invoice currency
  with the SEK statutory fee."""
  code = (currency or REMINDER_FEE_CURRENCY).upper()
  fee_shares_invoice_currency = code == REMINDER_FEE_CURRENCY
  fee = js_round2(reminder_fee) if to_double(reminder_fee) > 0 else Decimal(0)
  total = to_double(invoice_total) + to_double(interest_amount) + (to_double(fee) if fee_shares_invoice_currency else 0.0)
  return ReminderAmounts(currency=code, total_due=js_round2(total), fee_due_separately=Decimal(0) if fee_shares_invoice_currency else fee)
