"""The status an unsettled supplier invoice rests at, and the 'overdue' predicate it reads (port of
src/lib/bookkeeping/supplier-invoice-rest-status.ts). In the ledger kernel so the payment sync reads the same rule as the
supplier-invoices block (api.supplier_invoices.lifecycle re-exports all of it).

'overdue' is derived state (an unpaid payable past its due date) stored as a lifecycle status: the daily
update_overdue_supplier_invoices job flips 'registered'/'approved' rows there, so every path that changes due_date or
gates on the status uses the same predicate as the job. The job also skips migration-reset archives, a company-level
guard that is no part of this row-level predicate.
"""

from collections.abc import Mapping
from typing import Any, Literal, get_args

from api.common.dates import is_past_due
from api.money import to_double

FULLY_PAID_EPSILON = 0.005
""""Nothing left to pay": mirrors the job and the payment and match paths, so öre-level rounding never leaves a payable
looking unsettled."""

type UnsettledSupplierInvoiceStatus = Literal["registered", "approved", "overdue"]

UNSETTLED_SUPPLIER_INVOICE_STATUSES: tuple[UnsettledSupplierInvoiceStatus, ...] = get_args(UnsettledSupplierInvoiceStatus.__value__)
"""Statuses the overdue flip and un-flip own; exactly the statuses in which an invoice is still unsettled, so metadata
editing is allowed. Every other status is a settled or disputed state another flow owns."""


def is_overdue_payable(facts: Mapping[str, Any], today: str) -> bool:
  """isOverduePayable: a payable that has fallen due, the exact predicate update_overdue_supplier_invoices flips on.
  Credit notes are not payables, and a fully settled row has nothing to fall due."""
  if facts.get("is_credit_note"):
    return False
  if to_double(facts["remaining_amount"]) <= FULLY_PAID_EPSILON:
    return False
  return is_past_due(str(facts["due_date"]), today)


def resolve_unsettled_status(facts: Mapping[str, Any], today: str) -> UnsettledSupplierInvoiceStatus:
  """resolveUnsettledStatus: the status an unsettled invoice should rest at right now, the one definition every door that
  puts an invoice back asks (an undone payment and an undone credit included).

  The flip collapses 'registered' and 'approved' into 'overdue', so the way back needs approved_at: without it an
  un-flip would silently strip an attested invoice of its approval. Rows already 'overdue' when approved_at was
  introduced carry no timestamp and return to 'registered', where they can be approved again."""
  if is_overdue_payable(facts, today):
    return "overdue"
  return "approved" if facts.get("approved_at") else "registered"
