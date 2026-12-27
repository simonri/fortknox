"""When a customer invoice is overdue (port of src/lib/invoices/overdue.ts): derived, never stored.

A real invoice the customer still owes money on whose due date has passed (Europe/Stockholm calendar day). Nothing has to run for
it to become true, and extending the due date or registering the last payment ends it with no status write.

The stored status 'overdue' is legacy: a payment storno past the due date and the provider importers still write it. It is read
here as one more owed status, never as the overdue fact itself. Partly paid invoices with an open remainder are overdue too; their
status stays 'partially_paid' everywhere, and the views that list overdue invoices show the overdue fact next to it.

A status, never a booking: kontantmetoden and faktureringsmetoden read it the same way.
"""

import re
from collections.abc import Mapping
from typing import Any

from api.bookkeeping.credit_note_state import CREDIT_NOTE_SQL, EXCLUDE_CREDIT_NOTES_SQL, is_credit_note_document
from api.common.dates import days_between_iso, is_past_due, today_iso_stockholm
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES, is_owed_invoice_status

_OWED_STATUSES = ", ".join(f"'{status}'" for status in OWED_INVOICE_STATUSES)

# filterOwedInvoices: the receivables of an unaliased `invoices` query, the rows is_invoice_owed accepts.
OWED_INVOICES_SQL = f"status IN ({_OWED_STATUSES}) AND document_type = 'invoice' AND {EXCLUDE_CREDIT_NOTES_SQL} AND remaining_amount > 0"

_TODAY = "CAST(CAST(:today AS text) AS date)"

OVERDUE_INVOICE_SQL = f"{OWED_INVOICES_SQL} AND due_date < {_TODAY}"
"""filterOverdueInvoices on `invoices`: the owed ones past their due date on `:today`, the rows is_invoice_overdue accepts."""

# The complement of OVERDUE_INVOICE_SQL within sent/overdue.
_REPORTED_SENT_SQL = f"status IN ('sent', 'overdue') AND (document_type <> 'invoice' OR {CREDIT_NOTE_SQL} OR due_date >= {_TODAY} OR remaining_amount <= 0)"

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


def reported_status_filter(status: str, today: str | None = None) -> tuple[str, dict[str, Any]]:
  """filterInvoicesByReportedStatus: the SQL condition on `invoices` (and its parameters) for a status as effective_invoice_status
  reports it. 'overdue' is the overdue set (partly paid included, their status still says so), 'sent' a sent invoice that is not
  overdue, any other status the stored one."""
  if status not in ("overdue", "sent"):
    return "status = :reported_status", {"reported_status": status}
  today = today if today is not None else today_iso_stockholm()
  if not _ISO_DATE.fullmatch(today):
    raise ValueError(f"invoice overdue filter: invalid date {today!r}")
  return OVERDUE_INVOICE_SQL if status == "overdue" else _REPORTED_SENT_SQL, {"today": today}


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


def invoice_days_overdue(due_date: str, today: str | None = None) -> int | float:
  """invoiceDaysOverdue: whole days past the due date, at least 1 (the day after the due date is day 1)."""
  return max(1, days_between_iso(due_date, today if today is not None else today_iso_stockholm()))


def effective_invoice_status(invoice: Mapping[str, Any], today: str | None = None) -> str:
  """effectiveInvoiceStatus, the status every surface reports (lists, API, MCP): 'sent' and the legacy stored 'overdue' follow the
  due date, every other status is the stored one. Every action that accepts one of the pair accepts the other, so reporting either
  never promises an action the invoice refuses."""
  if invoice["status"] not in ("sent", "overdue"):
    return invoice["status"]
  return "overdue" if is_invoice_overdue(invoice, today) else "sent"
