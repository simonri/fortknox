"""Supplier-invoice lifecycle helpers (the attest step, what may be paid, the 'overdue' label): port of src/lib/supplier-invoices/lifecycle.ts (ported
early by purchasing.api.01). The rest status and the overdue predicate live in the ledger kernel
(api.bookkeeping.supplier_invoice_rest_status), re-exported here as in the TS.

'overdue' is derived state (an unpaid payable past its due date) stored as a lifecycle status: the daily
update_overdue_supplier_invoices job flips 'registered'/'approved' rows there, so every path that changes due_date or
gates on the status uses the same predicate as the cron.
"""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.supplier_invoice_rest_status import FULLY_PAID_EPSILON as FULLY_PAID_EPSILON
from api.bookkeeping.supplier_invoice_rest_status import UNSETTLED_SUPPLIER_INVOICE_STATUSES as UNSETTLED_SUPPLIER_INVOICE_STATUSES
from api.bookkeeping.supplier_invoice_rest_status import is_overdue_payable as is_overdue_payable
from api.bookkeeping.supplier_invoice_rest_status import resolve_unsettled_status as resolve_unsettled_status

# The statuses an invoice can still be attested in, while approved_at is null: the overdue cron puts unattested invoices
# in 'overdue' just by aging.
ATTESTABLE_SUPPLIER_INVOICE_STATUSES = ("registered", "overdue")

# The statuses past the attest step: an invoice that aged or is part paid is payable whatever its attest state.
PAYABLE_AFTER_ATTEST_STATUSES = ("approved", "overdue", "partially_paid")

# Fields copied onto the registration verifikat when it is posted (BFL 5 kap 6-7 §, #1230).
VERIFIKAT_CRITICAL_SUPPLIER_INVOICE_FIELDS = ("invoice_date", "supplier_invoice_number")


def is_unsettled_supplier_invoice_status(status: str | None) -> bool:
  return status in UNSETTLED_SUPPLIER_INVOICE_STATUSES


def company_attests_supplier_invoices(accounting_method: str | None, attest_policy_on: bool | None) -> bool:
  """Attest is a step before payment for the company's supplier invoices: it keeps faktureringsmetoden and has its
  attest policy on. Everywhere else a registered invoice is ready to pay as it stands. A company without a setting
  reads as faktureringsmetoden."""
  return accounting_method != "cash" and attest_policy_on is True


def can_approve_supplier_invoice(invoice: Mapping[str, Any]) -> bool:
  """The invoice can still be attested; approved_at (not the status) makes approval idempotent."""
  if invoice.get("approved_at"):
    return False
  return invoice.get("status") in ATTESTABLE_SUPPLIER_INVOICE_STATUSES


def payable_supplier_invoice_statuses(accounting_method: str | None, attest_policy_on: bool | None) -> tuple[str, ...]:
  """The statuses in which the product offers to settle a supplier invoice by hand ("Markera som betald" and the
  "Inlagd i banken" mark before it). Where the company attests, 'registered' waits for attest; elsewhere there is no
  attest step and a registered invoice is payable (crm#1141)."""
  if company_attests_supplier_invoices(accounting_method, attest_policy_on):
    return PAYABLE_AFTER_ATTEST_STATUSES
  return ("registered", *PAYABLE_AFTER_ATTEST_STATUSES)


def can_mark_supplier_invoice_paid(invoice: Mapping[str, Any], accounting_method: str | None, attest_policy_on: bool | None) -> bool:
  return invoice.get("status") in payable_supplier_invoice_statuses(accounting_method, attest_policy_on)


def can_mark_supplier_invoice_bank_entered(invoice: Mapping[str, Any], accounting_method: str | None, attest_policy_on: bool | None) -> bool:
  """Offered on exactly the rows "Markera som betald" is; a credit note is never a payment instruction. Clearing the
  mark is always allowed and does not go through here."""
  if invoice.get("is_credit_note"):
    return False
  return can_mark_supplier_invoice_paid(invoice, accounting_method, attest_policy_on)


def find_changed_verifikat_fields(update: Mapping[str, Any], existing: Mapping[str, Any]) -> list[str]:
  """The verifikat-critical fields an update would move (a key absent from the update is not a change; a resent
  stored value is not a change)."""
  changed: list[str] = []
  for field in VERIFIKAT_CRITICAL_SUPPLIER_INVOICE_FIELDS:
    if field not in update:
      continue
    current = existing.get(field)
    if update[field] != (str(current) if current is not None else None):
      changed.append(field)
  return changed


def find_locked_verifikat_fields(update: Mapping[str, Any], existing: Mapping[str, Any]) -> list[str]:
  """The verifikat-critical fields an update would change on an invoice whose registration entry is posted."""
  if not existing.get("registration_journal_entry_id"):
    return []
  return find_changed_verifikat_fields(update, existing)
