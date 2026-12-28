"""src/lib/invoices/consumer-credit.ts (ported early by invoicing.delta.03).

Konsumentkreditlag (2026:1011): an invoice a consumer pays afterwards is a credit (betalningsanstånd, 1 kap. 3 §). It
stays outside the act's credit assessment, pre-contract information and right of withdrawal only while it is a "särskild
fakturakredit" (1 kap. 3 §; exemptions in 2 kap. 9 §, 3 kap. 19 §, 4 kap. 21 §, 5 kap. 7 §, 6 kap. 13 §):

- the seller gives the credit itself,
- it carries no kreditkostnad (no interest, no fee for paying by invoice),
- it is due within 50 days of the day the goods or service were delivered.

Dröjsmålsränta and the statutory påminnelseavgift (lag 1981:739) are costs of being late, not of the credit, and do not
break the exemption (prop. 2025/26:223, kommentaren till 1 kap. 3 §).

A seller that is not a "mindre företag" selling online has 14 days instead; that seller is not who writes invoices here,
so the 50-day rule is the one enforced. The act applies to credit agreements entered into from 2026-11-20; the invoice
date stands in for that day. Outside the exemption the seller would need a credit assessment per invoice, which nothing
here supports, so the doors refuse instead.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from api.common.dates import add_days_iso
from api.money import to_double

CONSUMER_CREDIT_ACT_FROM = "2026-11-20"
CONSUMER_INVOICE_MAX_DAYS = 50


def consumer_credit_applies(customer_type: str | None, invoice_date: str) -> bool:
  """Whether an invoice to this customer on this date is a consumer credit."""
  return customer_type == "individual" and invoice_date >= CONSUMER_CREDIT_ACT_FROM


def consumer_invoice_terms(terms: int, customer_type: str | None, invoice_date: str) -> int:
  """Payment terms for a door that derives the due date itself (recurring run, webshop order, order or quote turned
  into an invoice): the terms asked for, held at 50 days for a consumer."""
  return min(terms, CONSUMER_INVOICE_MAX_DAYS) if consumer_credit_applies(customer_type, invoice_date) else terms


# A charge for being invoiced, by its usual names. A påminnelseavgift is a cost of being late, not of the credit: a line
# that names a reminder or a delay is never read as an invoice fee.
_INVOICE_FEE_TEXT = re.compile(r"(faktura|fakturerings|avi|aviserings)avgift|invoic(e|ing) fee|billing fee", re.IGNORECASE)
_LATE_PAYMENT_TEXT = re.compile(r"påminnelse|dröjsmål|försen|inkasso|reminder|late (fee|payment)|overdue", re.IGNORECASE)


def is_invoice_fee_line(line: Mapping[str, Any]) -> bool:
  """A line that charges the customer for paying by invoice."""
  if line.get("line_type") == "text":
    return False
  text = line.get("description") or ""
  return bool(_INVOICE_FEE_TEXT.search(text)) and not _LATE_PAYMENT_TEXT.search(text)


def consumer_credit_refusal(
  *,
  customer_type: str | None,
  document_type: str,
  invoice_date: str,
  due_date: str,
  delivery_date: str | None = None,
  total: Any,
  items: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
  """Why an invoice to a consumer would fall outside the särskild fakturakredit exemption ({code, details}), or None
  when it stays inside (or the act does not reach it). Offers, proformas and delivery notes ask for no payment; a credit
  note is no credit."""
  if document_type != "invoice" or to_double(total) <= 0:
    return None
  if not consumer_credit_applies(customer_type, invoice_date):
    return None

  fee_lines = [line.get("description") or "" for line in items if is_invoice_fee_line(line)]
  if fee_lines:
    return {"code": "INVOICE_CONSUMER_CREDIT_FEE", "details": {"lines": fee_lines}}

  # Delivery after the invoice date (an advance invoice) moves the count forward. Delivery before it does not move it
  # back: the terms are agreed on the invoice, and a late invoice would otherwise have no lawful due date.
  counted_from = delivery_date if delivery_date and delivery_date > invoice_date else invoice_date
  latest_due_date = add_days_iso(counted_from, CONSUMER_INVOICE_MAX_DAYS)
  if due_date > latest_due_date:
    return {
      "code": "INVOICE_CONSUMER_CREDIT_TERMS_TOO_LONG",
      "details": {"maxDays": CONSUMER_INVOICE_MAX_DAYS, "countedFrom": counted_from, "latestDueDate": latest_due_date, "dueDate": due_date},
    }
  return None
