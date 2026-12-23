"""What a credit note is, one answer for every list, payment gate, report and query (port of
src/lib/bookkeeping/credit-note-state.ts). In the ledger's package because the reports and the kontantmetod cut-off read
it too, and the kernel never imports api.invoices."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.common.js_json import js_to_number


def is_credit_note_document(invoice: Mapping[str, Any]) -> bool:
  """isCreditNoteDocument: whether a document of document_type 'invoice' is itself a credit note (kreditfaktura,
  ändringsfaktura in ML 17 kap 22-23 §§). One issued in-app points at its original (credited_invoice_id). One imported at
  a system change often does not and may carry an open-looking status such as 'paid', but every one totals below zero, as
  does any invoice that only takes money back. A read that needs the original itself asks credited_invoice_id: this says
  what the document is.

  `!!invoice.credited_invoice_id || Number(invoice.total ?? 0) < 0`."""
  if invoice.get("credited_invoice_id"):
    return True
  total = invoice.get("total")
  if total is None:
    return False
  if isinstance(total, str):
    return js_to_number(total) < 0
  if isinstance(total, bool | int | float | Decimal):
    return total < 0
  return False  # Number(object) is NaN, which is not below zero


def is_settled_credit_note(invoice: Mapping[str, Any]) -> bool:
  """isSettledCreditNote: a kreditfaktura the provider migration imported as settled. Accounted issues its own credit
  notes as 'sent' and reserves 'credited' for the invoice a credit note reverses; the migration gives every imported
  credit note 'credited', already netted into the balance of the invoice it credits, so reading it like an original
  counts each credit a second time."""
  return invoice.get("status") == "credited" and is_credit_note_document(invoice)


# excludeCreditNotes: the rows of `invoices` is_credit_note_document answers False for, as an SQL condition on unaliased
# columns. invoices.total defaults to 0 and no row has it null, so `>= 0` reads it as the predicate does.
EXCLUDE_CREDIT_NOTES_SQL = "credited_invoice_id IS NULL AND total >= 0"

# CREDIT_NOTE_OR_ARMS: the complement, for a query that keeps the credit notes.
CREDIT_NOTE_SQL = "(credited_invoice_id IS NOT NULL OR total < 0)"

# HAS_ISSUE_STEP_OR_ARMS: the rows that have an issue step. A linked credit note has its own, and what totals zero or more
# is no credit note. Left out is a negative row with no link, which no door issues, so nothing asks to have it sent.
HAS_ISSUE_STEP_SQL = "(credited_invoice_id IS NOT NULL OR total >= 0)"
