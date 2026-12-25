"""The fields of an issued self-billing invoice an update may not change (crm#1367): port of
src/lib/supplier-invoices/self-billing/edit-guard.ts (ported early by purchasing.delta.02)."""

from collections.abc import Mapping
from typing import Any


def self_billed_locked_fields(changes: Mapping[str, Any], existing: Mapping[str, Any]) -> list[str]:
  """Its number belongs to our series and its date is printed on the document the seller received: either change is a
  credit note and a new invoice, never an edit. The database refuses the number change anyway
  (guard_self_billing_identity)."""
  if not existing.get("is_self_billed"):
    return []
  return [field for field in ("supplier_invoice_number", "invoice_date") if field in changes and changes[field] != existing[field]]
