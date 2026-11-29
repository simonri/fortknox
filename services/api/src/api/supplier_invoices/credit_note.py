"""Where a supplier credit note rests, from the moment it is created: port of src/lib/supplier-invoices/credit-note.ts
(ported early by purchasing.api.01 for POST /supplier-invoices/{id}/credit).

A kreditfaktura from a supplier is the reversal of an invoice already registered: nothing is left to attest or pay, so
the row never enters the payable lifecycle. 'credited' is its resting status (CHECK
supplier_invoices_credit_note_not_payable).
"""

import math
from collections.abc import Mapping
from typing import Any

from api.money import to_double

SUPPLIER_CREDIT_NOTE_STATUS = "credited"


def supplier_credit_note_number(original_number: str, supplier_number: str | None) -> str:
  """The number a credit note row carries: the supplier's own, else KREDIT-<original>."""
  own = supplier_number.strip() if supplier_number else ""
  return own or f"KREDIT-{original_number}"


def build_supplier_credit_note_row(
  original: Mapping[str, Any],
  *,
  user_id: Any,
  company_id: Any,
  arrival_number: int,
  date: str,
  supplier_credit_note_number_: str | None = None,
  document_id: str | None = None,
) -> dict[str, Any]:
  """The supplier_invoices row for a credit note that reverses `original`."""
  return {
    "user_id": str(user_id),
    "company_id": str(company_id),
    "supplier_id": original["supplier_id"],
    "arrival_number": arrival_number,
    "supplier_invoice_number": supplier_credit_note_number(original["supplier_invoice_number"], supplier_credit_note_number_),
    "invoice_date": date,
    "due_date": date,
    "status": SUPPLIER_CREDIT_NOTE_STATUS,
    "currency": original["currency"],
    "exchange_rate": original.get("exchange_rate"),
    "vat_treatment": original.get("vat_treatment"),
    "reverse_charge": original.get("reverse_charge"),
    "subtotal": original.get("subtotal"),
    "subtotal_sek": original.get("subtotal_sek"),
    "vat_amount": original.get("vat_amount"),
    "vat_amount_sek": original.get("vat_amount_sek"),
    "total": original.get("total"),
    "total_sek": original.get("total_sek"),
    # A credit note is never a payable: nothing remains to pay on it.
    "remaining_amount": 0,
    "is_credit_note": True,
    "credited_invoice_id": original["id"],
    # The original's dimension bag, so the reversal nets against the same dimension cells.
    "default_dimensions": original.get("default_dimensions") or {},
    "document_id": document_id,
  }


def supplier_payable_effect_sek(total_sek: Any, is_credit_note: bool | None) -> float | None:
  """What a supplier invoice row does to leverantörsskulder (244x), in SEK: an invoice credits 2440 by its total, a
  kreditfaktura debits it (its total negated)."""
  if total_sek is None or isinstance(total_sek, bool):
    return None
  try:
    value = to_double(total_sek)
  except (TypeError, ValueError):
    return None
  if not math.isfinite(value):
    return None
  if not is_credit_note:
    return value
  return 0 if value == 0 else -abs(value)
