"""Eligibility rules for including a supplier invoice in a payment batch (port of
src/lib/payments/batch-eligibility.ts).

Single source of truth used by BOTH the preview and the create: create re-evaluates every invoice against the same
rules, so a row that changed between preview and create (paid meanwhile, due date moved, supplier details edited) is
rejected instead of silently paid on stale terms.

Warnings never block; exclusions always do. An un-attested invoice is a warning (mark-paid pays registered invoices
today, and sjalvbokforare have no attest step), while a missing payee is an exclusion (there is nothing to route the
payment to).
"""

from collections.abc import Mapping
from typing import Any, Literal

from api.common.zod import js_trim
from api.money import from_double, round_ore_double, to_double
from api.transactions.payments.supplier_payee import resolve_payment_reference, resolve_supplier_payee

# Statuses a payment instruction may be created for: exactly the set the mark-paid route accepts, so the batch can
# never contain an invoice the settlement path would refuse.
PAYABLE_SUPPLIER_INVOICE_STATUSES = ("registered", "approved", "partially_paid", "overdue")

_ORE_TOLERANCE = 0.005

type BatchExclusionReason = Literal["not_payable", "nothing_remaining", "credit_note", "foreign_currency", "payee_missing", "payee_invalid"]

# Swedbank rejects a creditor address without a town (Validex rules 237 + 222), and the address itself is mandatory;
# 'payee_city_missing' warns so the user fills in the supplier's city before the bank bounces the file.
type BatchItemWarning = Literal["unattested", "already_batched", "ocr_invalid", "payee_city_missing"]


def iso_day(value: Any) -> str:
  """A date column as the 'YYYY-MM-DD' text PostgREST sent the TS (a string passes through)."""
  return value if isinstance(value, str) else value.isoformat()


def evaluate_invoice_for_batch(invoice: Mapping[str, Any], supplier: Mapping[str, Any], options: Mapping[str, Any]) -> dict[str, Any]:
  """`{"eligible": True, "defaults": {"amount", "payment_date"}, "payee", "reference", "warnings", "active_batch_id"}`
  or `{"eligible": False, "reason"}`.

  `invoice` carries the BatchInvoiceFacts (id, status, approved_at, due_date, remaining_amount, currency,
  is_credit_note, payment_reference, supplier_invoice_number); `supplier` the payee columns and city. `options`:
  `today` (ISO yyyy-MM-dd, passed in so preview and create agree within a request) and `active_batch_id_by_invoice`
  (invoice id -> the active batch it already sits in)."""
  if invoice["is_credit_note"]:
    return {"eligible": False, "reason": "credit_note"}
  if invoice["status"] not in PAYABLE_SUPPLIER_INVOICE_STATUSES:
    return {"eligible": False, "reason": "not_payable"}
  remaining = to_double(invoice["remaining_amount"])
  if remaining <= _ORE_TOLERANCE:
    return {"eligible": False, "reason": "nothing_remaining"}
  if invoice["currency"] != "SEK":
    return {"eligible": False, "reason": "foreign_currency"}

  resolution = resolve_supplier_payee(supplier)
  if not resolution["ok"]:
    return {"eligible": False, "reason": resolution["reason"]}

  resolved = resolve_payment_reference(invoice)

  warnings: list[str] = []
  if not invoice.get("approved_at"):
    warnings.append("unattested")
  active_map = options.get("active_batch_id_by_invoice") or {}
  active_batch_id = active_map.get(str(invoice["id"]))
  if active_batch_id:
    warnings.append("already_batched")
  if resolved["ocr_invalid"]:
    warnings.append("ocr_invalid")
  city = supplier.get("city")
  if not (isinstance(city, str) and js_trim(city)):
    warnings.append("payee_city_missing")

  due_date = iso_day(invoice["due_date"])
  today = options["today"]
  return {
    "eligible": True,
    "defaults": {
      "amount": from_double(round_ore_double(remaining)),
      # A due date in the future is honored; a passed one pays as soon as the bank can execute.
      "payment_date": due_date if due_date > today else today,
    },
    "payee": resolution["payee"],
    "reference": resolved["reference"],
    "warnings": warnings,
    "active_batch_id": active_batch_id or None,
  }
