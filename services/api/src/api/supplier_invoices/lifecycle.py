"""Supplier-invoice lifecycle helpers for the 'overdue' label: port of src/lib/supplier-invoices/lifecycle.ts (ported
early by purchasing.api.01).

'overdue' is derived state (an unpaid payable past its due date) stored as a lifecycle status: the daily
update_overdue_supplier_invoices job flips 'registered'/'approved' rows there, so every path that changes due_date or
gates on the status uses the same predicate as the cron.
"""

from collections.abc import Mapping
from typing import Any

from api.money import to_double

# "Nothing left to pay" threshold, mirroring the cron and the payment/match paths.
FULLY_PAID_EPSILON = 0.005

# Statuses the overdue flip/un-flip owns; exactly the statuses in which metadata editing is allowed.
UNSETTLED_SUPPLIER_INVOICE_STATUSES = ("registered", "approved", "overdue")

# Statuses in which "Inlagd i banken" (#2220) can be recorded.
BANK_ENTERED_SUPPLIER_INVOICE_STATUSES = ("approved", "overdue", "partially_paid")

# Fields copied onto the registration verifikat when it is posted (BFL 5 kap 6-7 §, #1230).
VERIFIKAT_CRITICAL_SUPPLIER_INVOICE_FIELDS = ("invoice_date", "supplier_invoice_number")


def is_unsettled_supplier_invoice_status(status: str | None) -> bool:
  return status in UNSETTLED_SUPPLIER_INVOICE_STATUSES


def is_overdue_payable(facts: Mapping[str, Any], today: str) -> bool:
  """The exact predicate update_overdue_supplier_invoices() flips on: not a credit note, money left, due before
  today."""
  if facts.get("is_credit_note"):
    return False
  if to_double(facts["remaining_amount"]) <= FULLY_PAID_EPSILON:
    return False
  return str(facts["due_date"]) < today


def resolve_unsettled_status(facts: Mapping[str, Any], today: str) -> str:
  """The status an unsettled invoice should rest at right now: 'overdue' when it has fallen due, else 'approved' when
  approved_at is set, else 'registered'."""
  if is_overdue_payable(facts, today):
    return "overdue"
  return "approved" if facts.get("approved_at") else "registered"


def can_approve_supplier_invoice(invoice: Mapping[str, Any]) -> bool:
  if invoice.get("approved_at"):
    return False
  return invoice.get("status") in ("registered", "overdue")


def can_mark_supplier_invoice_bank_entered(invoice: Mapping[str, Any]) -> bool:
  if invoice.get("is_credit_note"):
    return False
  return invoice.get("status") in BANK_ENTERED_SUPPLIER_INVOICE_STATUSES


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
