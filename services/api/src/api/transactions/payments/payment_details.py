"""The payment details a document states for its payee (bankgiro, plusgiro, IBAN, BIC), each validated on its own: port of
src/lib/payments/payment-details.ts.

A behaving stub (PLAN 4.10): purchasing.delta.10 moved it here from supplier_invoices/payment_details_backfill.py, where
the previous pin had it, and added stated_payee_columns; banking.api.17 ports its test file and closes it. Supplier invoices
keep the details as the invoice's stated payee and fill the supplier card's gaps with them; payments compares the stated
payee with the card before it pays.
"""

from collections.abc import Mapping
from typing import Any, TypedDict

from api.cash_accounts.service import normalize_iban
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.payment_files.luhn import format_bankgiro_number, format_plusgiro_number, validate_bankgiro_number, validate_plusgiro_number


class SupplierPaymentDetails(TypedDict, total=False):
  bankgiro: str | None
  plusgiro: str | None
  iban: str | None
  bic: str | None


class StatedPayeeColumns(TypedDict):
  """supplier_invoices.payee_* columns: the payee the invoice document states."""

  payee_bankgiro: str | None
  payee_plusgiro: str | None
  payee_iban: str | None
  payee_bic: str | None


def is_valid_iban(raw: str | None) -> bool:
  """ISO 7064 mod 97-10 over the rearranged IBAN; the cheap check that rejects a misread digit."""
  iban = normalize_iban(raw)
  if not iban or not js_re(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$").search(iban):
    return False
  rearranged = iban[4:] + iban[:4]
  remainder = 0
  for ch in rearranged:
    value = str(ord(ch) - 55) if ch >= "A" else ch
    for digit in value:
      remainder = (remainder * 10 + int(digit)) % 97
  return remainder == 1


def _compact_upper(raw: str | None) -> str:
  return js_re(r"\s+", "g").sub("", raw or "").upper()


def is_valid_bic(raw: str | None) -> bool:
  return js_re(r"^[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?$").search(_compact_upper(raw)) is not None


def clean_supplier_payment_details(details: Mapping[str, Any] | None) -> SupplierPaymentDetails:
  """The details worth writing: each one validated on its own, so a misread bankgiro never blocks a correct IBAN."""
  details = details or {}
  out: SupplierPaymentDetails = {}
  bg = js_trim(details.get("bankgiro") or "")
  if bg and validate_bankgiro_number(bg):
    out["bankgiro"] = format_bankgiro_number(bg)
  pg = js_trim(details.get("plusgiro") or "")
  if pg and validate_plusgiro_number(pg):
    out["plusgiro"] = format_plusgiro_number(pg)
  if is_valid_iban(details.get("iban")):
    out["iban"] = normalize_iban(details.get("iban"))
  if is_valid_bic(details.get("bic")):
    out["bic"] = _compact_upper(details.get("bic"))
  return out


def stated_payee_columns(details: Mapping[str, Any] | None) -> StatedPayeeColumns:
  """The payee a document states, validated the same way as the backfill, as the supplier invoice's own columns. Unlike the
  backfill this never defers to the supplier card: the invoice keeps what IT says, so a payment can compare the two and stop
  on a changed account instead of silently paying whichever one it happened to read."""
  clean = clean_supplier_payment_details(details)
  return {"payee_bankgiro": clean.get("bankgiro"), "payee_plusgiro": clean.get("plusgiro"), "payee_iban": clean.get("iban"), "payee_bic": clean.get("bic")}
