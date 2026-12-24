"""src/lib/invoices/resend-eligibility.ts (ported early by invoicing.api.15): whether the invoice itself may be emailed again
as a copy ("Skicka igen", crm#1339).

Issued and still unpaid. The copy email repeats the amount to pay, so a paid or partly paid invoice would invite a second
payment; a paid one has the betalningsbekräftelse instead. A credited or cancelled invoice is no longer a payment request
at all."""

from collections.abc import Mapping
from typing import Any

_RESENDABLE_STATUSES = ("sent", "overdue")


def is_invoice_resend_eligible(invoice: Mapping[str, Any]) -> bool:
  """A faktura or a kreditfaktura (quotes, proformas and delivery notes have their own flows) in a resendable status. The
  other half of the rule is the delivery history: only a file emailed from here and archived is sent again."""
  return (invoice.get("document_type") or "invoice") == "invoice" and invoice["status"] in _RESENDABLE_STATUSES
