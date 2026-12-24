"""src/lib/invoices/amount-due.ts (ported early by invoicing.api.01): what an invoice still asks the customer to pay,
ONE definition for the PDF payment box and every payment QR (Swish, payment link, bank app).

Amounts are the TS's doubles, returned as floats (the callers format or encode them as the TS did).
"""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.invoices.rounding import get_amount_to_pay
from api.money import round_ore_double, to_double

_NON_PAYABLE_STATUSES = frozenset(("paid", "cancelled", "credited"))


def is_invoice_payable_status(invoice: Mapping[str, Any]) -> bool:
  """A real faktura (not a credit note, proforma, quote or delivery note) that is not paid, cancelled or credited."""
  if (invoice.get("document_type") or "invoice") != "invoice":
    return False
  if is_credit_note_document(invoice):
    return False
  status = invoice.get("status")
  return not (status and status in _NON_PAYABLE_STATUSES)


def partly_paid_remainder(invoice: Mapping[str, Any], amount_to_pay: Any) -> float:
  """remaining_amount when it is a number (the ledger's own figure), else Att betala minus what was paid; never
  negative, öre-rounded."""
  remaining = invoice.get("remaining_amount")
  if remaining is not None and not isinstance(remaining, bool) and not isinstance(remaining, str):
    remainder = to_double(remaining)
  else:
    remainder = to_double(amount_to_pay) - to_double(invoice.get("paid_amount") or 0)
  return max(0.0, round_ore_double(remainder))


def invoice_amount_due(invoice: Mapping[str, Any], company: Mapping[str, Any] | None) -> float:
  """0 when not a payment request, the remainder when partly paid, otherwise Att betala; never negative."""
  if not is_invoice_payable_status(invoice):
    return 0.0
  to_pay = get_amount_to_pay(invoice, company).to_pay
  if invoice.get("status") == "partially_paid":
    return partly_paid_remainder(invoice, to_pay)
  return max(0.0, round_ore_double(to_double(to_pay)))
