"""src/lib/invoices/payment-confirmation.ts (ported early by invoicing.api.01): which invoices may be handed to the
customer as a betalningsbekräftelse (#1693): a real faktura whose status is `paid`. Shared by the PDF route
(`?variant=paid`) and the send-confirmation route."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.credit_note_state import is_credit_note_document


def is_payment_confirmation_eligible(invoice: Mapping[str, Any]) -> bool:
  if is_credit_note_document(invoice):
    return False
  if (invoice.get("document_type") or "invoice") != "invoice":
    return False
  return invoice.get("status") == "paid"
