"""When a customer invoice is overdue (port of src/lib/invoices/overdue.ts, invoicing.api.25).

In part: the SQL filters and the row predicates (is_invoice_owed and is_invoice_overdue ported early by invoicing.api.20).
"""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.credit_note_state import EXCLUDE_CREDIT_NOTES_SQL, is_credit_note_document
from api.common.dates import is_past_due, today_iso_stockholm
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES, is_owed_invoice_status

_OWED_STATUSES = ", ".join(f"'{status}'" for status in OWED_INVOICE_STATUSES)

# filterOwedInvoices: the receivables of an unaliased `invoices` query (ported early by invoicing.delta.08).
OWED_INVOICES_SQL = f"status IN ({_OWED_STATUSES}) AND document_type = 'invoice' AND {EXCLUDE_CREDIT_NOTES_SQL} AND remaining_amount > 0"

OVERDUE_INVOICE_SQL = """status IN ('sent', 'overdue', 'partially_paid') AND document_type = 'invoice'
  AND credited_invoice_id IS NULL AND total >= 0 AND remaining_amount > 0 AND due_date < CAST(CAST(:today AS text) AS date)"""
"""filterOverdueInvoices as a WHERE clause on `invoices`: owed, a real faktura, not a credit note, an open remainder, past
its due date on `:today`. The real rule, ahead of invoicing's port (RULINGS ruling 1; tax.web.01's Viktiga datum)."""


def is_invoice_owed(invoice: Mapping[str, Any]) -> bool:
  """isInvoiceOwed: the customer still owes on this invoice, whatever the due date; the row predicate of OWED_INVOICES_SQL. A missing
  remaining amount counts as still owed; a proforma, delivery note or quote carries a date but no receivable."""
  if not is_owed_invoice_status(invoice["status"]) or (invoice.get("document_type") or "invoice") != "invoice" or is_credit_note_document(invoice):
    return False
  remaining = invoice.get("remaining_amount")
  return remaining is None or remaining > 0


def is_invoice_overdue(invoice: Mapping[str, Any], today: str | None = None) -> bool:
  """isInvoiceOverdue: owed and past its due date (the day after the due date is the first overdue day); `today` defaults to the
  Swedish day."""
  due_date = invoice.get("due_date")
  return is_invoice_owed(invoice) and bool(due_date) and is_past_due(str(due_date), today if today is not None else today_iso_stockholm())
