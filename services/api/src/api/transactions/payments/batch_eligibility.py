"""Eligibility rules for including a supplier invoice in a payment batch (port of
src/lib/payments/batch-eligibility.ts).

Single source of truth used by BOTH the preview and the create: create re-evaluates every invoice against the same
rules, so a row that changed between preview and create (paid meanwhile, due date moved, supplier details edited) is
rejected instead of silently paid on stale terms.

Warnings never block; exclusions always do. An un-attested invoice is a warning (mark-paid pays registered invoices
today), while a missing payee is an exclusion (there is nothing to route the payment to). The warning is only for a company
that attests at all: kontantmetoden has no attest step, so there it would sit on every line and mean nothing (crm#1141);
the caller reads that through the attest gate (attest_gate). With the company's attest policy on, an invoice the policy
requires attest for and has not got it is an exclusion instead (attest_required), read through the same gate.
"""

from collections.abc import Mapping
from typing import Any, Literal

from api.common.zod import js_trim
from api.money import from_double, round_ore_double, to_double
from api.transactions.payments.bank_days import bank_day_on_or_before_iso
from api.transactions.payments.supplier_payee import resolve_payment_reference, resolve_supplier_payee

# Statuses a payment instruction may be created for: exactly the set the mark-paid route accepts, so the batch can
# never contain an invoice the settlement path would refuse.
PAYABLE_SUPPLIER_INVOICE_STATUSES = ("registered", "approved", "partially_paid", "overdue")

_ORE_TOLERANCE = 0.005

# reference_missing: no valid OCR and no supplier invoice number, so the payment would reach the supplier with nothing to
# match it by. attest_required: the attest policy requires attest for the invoice and it has not been given. auto_debit: the
# supplier debits the invoice itself (autogiro, account debit), paying it as well would pay it twice (crm#1463).
# payee_unconfirmed / payee_rejected (src/lib/payments/payee-change.ts PayeeHold): the invoice states an account the company
# does not have for the supplier and nobody has confirmed it, or a person rejected it.
type BatchExclusionReason = Literal[
  "not_payable",
  "nothing_remaining",
  "credit_note",
  "foreign_currency",
  "payee_missing",
  "payee_invalid",
  "reference_missing",
  "attest_required",
  "auto_debit",
  "payee_unconfirmed",
  "payee_rejected",
]

# Swedbank rejects a creditor address without a town (Validex rules 237 + 222), and the address itself is mandatory;
# 'payee_city_missing' warns so the user fills in the supplier's city before the bank bounces the file.
type BatchItemWarning = Literal["unattested", "already_batched", "ocr_invalid", "payee_city_missing"]


def iso_day(value: Any) -> str:
  """A date column as the 'YYYY-MM-DD' text PostgREST sent the TS (a string passes through)."""
  return value if isinstance(value, str) else value.isoformat()


def default_payment_date(due_date: str, today: str) -> str:
  """The day a supplier invoice is paid unless someone picks another: its due date, or the last banking day before it when
  it falls on a weekend or holiday. A bank pays a non-banking day on the next banking day, which is after the due date
  (crm#1595). A due date that has passed, or whose banking day has, pays as soon as the bank can execute: today."""
  return max(bank_day_on_or_before_iso(due_date), today)


def evaluate_invoice_for_batch(invoice: Mapping[str, Any], supplier: Mapping[str, Any], options: Mapping[str, Any]) -> dict[str, Any]:
  """`{"eligible": True, "defaults": {"amount", "payment_date"}, "payee", "reference", "warnings", "active_batch_id"}`
  or `{"eligible": False, "reason"}`.

  `invoice` carries the BatchInvoiceFacts (id, status, approved_at, due_date, remaining_amount, currency,
  is_credit_note, payment_reference, supplier_invoice_number, auto_debit?, payee_hold?: what holds a payment back until a
  person decides on the account the invoice states); `supplier` the payee columns and city. `options`: `today` (ISO
  yyyy-MM-dd, passed in so preview and create agree within a request), `active_batch_id_by_invoice` (invoice id -> the
  active batch it already sits in), `attest_blocked` (ids of the invoices payment waits with under the attest policy) and
  `company_attests` (whether the company attests supplier invoices at all; absent reads as True)."""
  if invoice["is_credit_note"]:
    return {"eligible": False, "reason": "credit_note"}
  if invoice["status"] not in PAYABLE_SUPPLIER_INVOICE_STATUSES:
    return {"eligible": False, "reason": "not_payable"}
  remaining = to_double(invoice["remaining_amount"])
  if remaining <= _ORE_TOLERANCE:
    return {"eligible": False, "reason": "nothing_remaining"}
  if invoice.get("auto_debit"):
    return {"eligible": False, "reason": "auto_debit"}
  if invoice["currency"] != "SEK":
    return {"eligible": False, "reason": "foreign_currency"}
  # Before the payee: the card may be the old account or empty, and the reason a person must act on is the account the
  # invoice states.
  if invoice.get("payee_hold"):
    return {"eligible": False, "reason": invoice["payee_hold"]}
  if str(invoice["id"]) in (options.get("attest_blocked") or ()):
    return {"eligible": False, "reason": "attest_required"}

  resolution = resolve_supplier_payee(supplier)
  if not resolution["ok"]:
    return {"eligible": False, "reason": resolution["reason"]}

  resolved = resolve_payment_reference(invoice)
  if resolved["reference"] is None:
    return {"eligible": False, "reason": "reference_missing"}

  warnings: list[str] = []
  if options.get("company_attests") is not False and not invoice.get("approved_at"):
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

  return {
    "eligible": True,
    "defaults": {
      "amount": from_double(round_ore_double(remaining)),
      "payment_date": default_payment_date(iso_day(invoice["due_date"]), options["today"]),
    },
    "payee": resolution["payee"],
    "reference": resolved["reference"],
    "warnings": warnings,
    "active_batch_id": active_batch_id or None,
  }
