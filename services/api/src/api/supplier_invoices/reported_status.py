""" "Attested" and "overdue" for a supplier invoice, as every list and filter reports them: port of
src/lib/supplier-invoices/reported-status.ts (#207).

The stored status holds one word, and the nightly flip writes 'overdue' over both 'registered' and 'approved'. Both facts
are read from what they hang on instead: the attest mark, and the due date with money left. One invoice can be both:
attested and past due.
"""

from collections.abc import Mapping
from datetime import date
from typing import Any

from api.common.dates import today_iso_stockholm
from api.supplier_invoices.lifecycle import UNSETTLED_SUPPLIER_INVOICE_STATUSES, is_overdue_payable, is_unsettled_supplier_invoice_status
from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES


def is_supplier_invoice_attested(invoice: Mapping[str, Any]) -> bool:
  """approved_at is the mark the attest service sets, and nothing clears it. The stored status 'approved' without a mark is
  the other shape (rows inserted so, or rested there by a payment undo, crm#2165): it can no longer be attested, so it is
  past the attest step for every reader."""
  return bool(invoice.get("approved_at")) or invoice["status"] == "approved"


def is_attested_awaiting_payment(invoice: Mapping[str, Any]) -> bool:
  """Attesterade: attested and nothing paid yet, whatever the due date did to the stored status."""
  return is_unsettled_supplier_invoice_status(invoice["status"]) and is_supplier_invoice_attested(invoice)


def is_supplier_invoice_overdue(invoice: Mapping[str, Any], today: str | None = None) -> bool:
  """A payable with money left whose due date has passed, in a status that can still be paid. Computed, so it holds for a
  part-paid invoice and in the hours before the flip; a disputed invoice is held back on purpose and is not overdue."""
  if invoice["status"] not in PAYABLE_SUPPLIER_INVOICE_STATUSES or not invoice.get("due_date"):
    return False
  return is_overdue_payable(
    {"due_date": invoice["due_date"], "remaining_amount": invoice.get("remaining_amount") or 0, "is_credit_note": invoice.get("is_credit_note")},
    today or today_iso_stockholm(),
  )


def reported_status_filter(status: str, today: str | None = None, *, alias: str = "supplier_invoices") -> tuple[str, dict[str, Any]]:
  """filterSupplierInvoicesByReportedStatus: the SQL condition (and its parameters) that narrows supplier_invoices to one
  reported status. 'approved' is the rows is_attested_awaiting_payment accepts and 'overdue' the rows
  is_supplier_invoice_overdue accepts; every other status is the stored one."""
  if status == "approved":
    return (
      f"{alias}.status = ANY(:reported_statuses) AND ({alias}.status = 'approved' OR {alias}.approved_at IS NOT NULL)",
      {"reported_statuses": list(UNSETTLED_SUPPLIER_INVOICE_STATUSES)},
    )
  if status == "overdue":
    return (
      f"{alias}.status = ANY(:reported_statuses) AND NOT {alias}.is_credit_note AND {alias}.remaining_amount > 0.005 AND {alias}.due_date < :reported_today",
      {"reported_statuses": list(PAYABLE_SUPPLIER_INVOICE_STATUSES), "reported_today": date.fromisoformat(today or today_iso_stockholm())},
    )
  return f"{alias}.status = :reported_status", {"reported_status": status}
