"""Which customer documents a bank row can settle (port of src/lib/transactions/invoice-document-refusal.ts, banking.api.18;
ported early by banking.delta.02): one definition behind the single match (book_customer_bank_match), the batch
allocation, a bank row linked to a verifikat with an invoice, and the suggestion pool.

Only a faktura carries a receivable: a proforma, quote or delivery note has no VAT obligation and no binding payment (ML
17 kap 24 §), and a credit note is no payment target. An original with an active credit note is on its way to being
cancelled: its receivable is the credit note's business now.
"""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.credit_note_state import is_credit_note_document


def is_active_credit_note(credit_note: Mapping[str, Any]) -> bool:
  """A credit note that counts: not cancelled and not half-created."""
  return credit_note.get("status") != "cancelled" and credit_note.get("creation_complete") is not False


def has_active_credit_note(invoice: Mapping[str, Any]) -> bool:
  """A credit note against this invoice that counts, off the read's `credit_notes` embed ({status, creation_complete}); a
  read without it sees no credit note."""
  return any(is_active_credit_note(credit_note) for credit_note in invoice.get("credit_notes") or [])


def invoice_document_refusal(invoice: Mapping[str, Any]) -> dict[str, Any] | None:
  """Why a bank row cannot settle this document as {code, details?}, or None when it can."""
  document_type = invoice.get("document_type") if invoice.get("document_type") is not None else "invoice"
  if document_type != "invoice":
    return {"code": "MATCH_INVOICE_NOT_INVOICE_TYPE", "details": {"documentType": document_type}}
  if is_credit_note_document(invoice):
    return {"code": "MATCH_INVOICE_CREDIT_NOTE"}
  if has_active_credit_note(invoice):
    return {"code": "MATCH_INVOICE_CREDIT_NOTE", "details": {"reason": "active_credit_note"}}
  return None
