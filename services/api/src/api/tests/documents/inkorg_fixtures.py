"""src/lib/inkorg/__tests__/fixtures.ts for the server-side inkorg tests (pairs, same-invoice)."""

from typing import Any


def make_item(**overrides: Any) -> dict[str, Any]:
  """An inbox item as GET /items answers it: received, unread, from an upload. Override what a test is about."""
  return {
    "id": "item-1",
    "status": "received",
    "source": "upload",
    "created_at": "2026-10-01T09:00:00.000Z",
    "channel_context": None,
    "document_id": "doc-1",
    "extracted_data": None,
    "kind_hint": None,
    "routed_to_arkiv_at": None,
    "matched_transaction_id": None,
    "created_supplier_invoice_id": None,
    "created_journal_entry_id": None,
    "matched_transaction_journal_entry_id": None,
    "underlag_status": None,
    "email_from": None,
    "email_subject": None,
    "error_message": None,
    **overrides,
  }


def reading(
  *,
  supplier: dict[str, Any] | None = None,
  invoice: dict[str, Any] | None = None,
  totals: dict[str, Any] | None = None,
  documentKind: str | None = None,
  payment: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """A reading with only what a test sets; everything else empty."""
  empty_supplier = {"name": None, "orgNumber": None, "vatNumber": None, "address": None, "bankgiro": None, "plusgiro": None, "iban": None, "bic": None}
  empty_invoice = {"invoiceNumber": None, "invoiceDate": None, "dueDate": None, "paymentReference": None, "currency": "SEK"}
  return {
    "supplier": {**empty_supplier, **(supplier or {})},
    "invoice": {**empty_invoice, **(invoice or {})},
    "lineItems": [],
    "totals": {"subtotal": None, "vatAmount": None, "total": None, **(totals or {})},
    "vatBreakdown": [],
    "confidence": 0.9,
    "documentKind": documentKind,
    "payment": payment,
  }
