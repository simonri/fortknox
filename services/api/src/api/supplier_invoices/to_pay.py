"""Which supplier invoices wait to be paid: port of src/lib/supplier-invoices/to-pay.ts. One answer for the Att betala tab
and its count, the Att göra row and status=to_pay in the list route and the agent's list.

An invoice waits to be paid when the payment file would pay it and nobody has started to: a payable status, money left, not
a credit note, not debited by the supplier itself (crm#1463), not at the bank, and not held by the attest policy. A payment
file keeps the invoice waiting: a generated file may never have reached the bank.
"""

from collections.abc import Mapping
from typing import Any

from api.supplier_invoices.lifecycle import FULLY_PAID_EPSILON
from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES


def waits_to_be_paid(invoice: Mapping[str, Any], *, at_the_bank: bool, waits_for_attest: bool) -> bool:
  """`at_the_bank`: an open bank payment covers it, or the "Inlagd i banken" tick still holds. `waits_for_attest`: the
  attest policy requires attest for it and it has not been given."""
  if invoice.get("is_credit_note") or invoice["status"] not in PAYABLE_SUPPLIER_INVOICE_STATUSES:
    return False
  # A missing amount counts as money left: the caller did not read it.
  remaining = invoice.get("remaining_amount")
  if remaining is not None and float(remaining) <= FULLY_PAID_EPSILON:
    return False
  if invoice.get("auto_debit"):
    return False
  return not at_the_bank and not waits_for_attest
