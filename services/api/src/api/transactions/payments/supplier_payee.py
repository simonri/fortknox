"""Payee and payment-reference resolution for supplier payment files (port of src/lib/payments/supplier-payee.ts).

A payee is the routing target a payment instruction addresses. Suppliers store their payment details across five
columns of mixed quality (bankgiro, plusgiro, structured clearing_number + account_number, and the legacy free-text
bank_account); this module is the single place that turns them into a validated, discriminated payee or an explicit
failure. Nothing downstream may guess: an ambiguous digit blob must become 'payee_invalid', never a payment to the
wrong account.

Priority mirrors the suppliers list page (bankgiro before plusgiro before bank account) minus IBAN, which v1 does not
pay to (SEK domestic only).

Payees are dicts in the TS's discriminated shapes: `{"type": "bankgiro", "bankgiro"}`, `{"type": "plusgiro",
"plusgiro"}` or `{"type": "bank_account", "clearing", "account"}`; a reference is `{"type": "ocr" |
"invoice_number", "value"}`.
"""

import unicodedata
from collections.abc import Mapping
from typing import Any, Literal

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.payment_files import service as luhn
from api.salary import service as bank_account

type SupplierPayee = dict[str, str]
type PaymentReference = dict[str, str]
type PayeeFailure = Literal["payee_missing", "payee_invalid"]

# Free-text bank_account values are accepted only when they carry an explicit clearing/account separator:
# "8327-9 123456789", "3300-1234567". A bare digit blob cannot be split safely (is 83279123456789 clearing 8327 or
# 8327-9?), so it resolves to payee_invalid.
_FREE_TEXT_BANK_ACCOUNT = js_re(r"^(\d{4}|8\d{4})[-\s]+([\d\s-]{5,15})$")
_NON_DIGIT = js_re(r"\D")


def digits(value: str | None) -> str:
  return _NON_DIGIT.sub("", value or "")


def _present(value: Any) -> bool:
  """`value?.trim()` is truthy."""
  return isinstance(value, str) and js_trim(value) != ""


def resolve_supplier_payee(supplier: Mapping[str, Any]) -> dict[str, Any]:
  """The payee a supplier payment should be routed to, `{"ok": True, "payee"}`, or an explicit failure `{"ok": False,
  "reason": "payee_missing" | "payee_invalid"}`. A present-but-invalid value in a higher-priority field fails the
  resolution rather than falling through: silently paying a supplier's plusgiro because its bankgiro has a typo hides
  the typo forever."""
  bankgiro = supplier.get("bankgiro")
  if _present(bankgiro):
    if not luhn.validate_bankgiro_number(bankgiro):
      return {"ok": False, "reason": "payee_invalid"}
    return {"ok": True, "payee": {"type": "bankgiro", "bankgiro": digits(bankgiro)}}

  plusgiro = supplier.get("plusgiro")
  if _present(plusgiro):
    if not luhn.validate_plusgiro_number(plusgiro):
      return {"ok": False, "reason": "payee_invalid"}
    return {"ok": True, "payee": {"type": "plusgiro", "plusgiro": digits(plusgiro)}}

  clearing = digits(supplier.get("clearing_number"))
  account = digits(supplier.get("account_number"))
  if clearing or account:
    # The same definition the pain.001 generator resolves the payee with, so a payee accepted here is one the file
    # can carry.
    if not bank_account.resolve_domestic_bank_account(clearing, account)["ok"]:
      return {"ok": False, "reason": "payee_invalid"}
    return {"ok": True, "payee": {"type": "bank_account", "clearing": clearing, "account": account}}

  free_text = supplier.get("bank_account")
  free_text = js_trim(free_text) if isinstance(free_text, str) else None
  if free_text:
    match = _FREE_TEXT_BANK_ACCOUNT.search(free_text)
    if match is None:
      return {"ok": False, "reason": "payee_invalid"}
    ft_clearing = match[1]
    ft_account = digits(match[2])
    if not bank_account.resolve_domestic_bank_account(ft_clearing, ft_account)["ok"]:
      return {"ok": False, "reason": "payee_invalid"}
    return {"ok": True, "payee": {"type": "bank_account", "clearing": ft_clearing, "account": ft_account}}

  return {"ok": False, "reason": "payee_missing"}


def format_payee_label(payee: Mapping[str, str]) -> str:
  """Human-readable payee label for previews and batch views: "BG 5050-1055"."""
  match payee["type"]:
    case "bankgiro":
      bg = payee["bankgiro"]
      return f"BG {_head(bg, 4)}-{_tail(bg, 4)}"
    case "plusgiro":
      pg = payee["plusgiro"]
      return f"PG {_head(pg, 1)}-{_tail(pg, 1)}"
    case _:
      return f"{payee['clearing']} {payee['account']}"


def _head(value: str, n: int) -> str:
  """`value.slice(0, value.length - n)` (a negative end counts from the end, as Python's does)."""
  return value[: len(value) - n]


def _tail(value: str, n: int) -> str:
  """`value.slice(-n)`."""
  return value[-n:]


# The receiver-side giro message field is 25 positions. The payment file cuts its unstructured remittance (Ustrd) to it, and
# Open Payments' swedish-giro product takes a message (invoiceRef) of 1 to 25 characters and refuses a longer one before the
# bank sees it (REFERENCE_INVALID, crm#1875).
GIRO_MESSAGE_MAX = 25


def giro_message(value: str) -> str:
  """A free-text payment message as a giro takes it: composed (NFC, so an "ö" written as "o" plus a mark counts as one
  character and is never split), trimmed, then the first GIRO_MESSAGE_MAX characters, without a trailing space left by the
  cut. Empty when nothing is left."""
  return js_trim(js_trim(unicodedata.normalize("NFC", value))[:GIRO_MESSAGE_MAX])


def resolve_payment_reference(invoice: Mapping[str, Any]) -> dict[str, Any]:
  """The reference the receiver uses to match the payment to the invoice: `{"reference", "ocr_invalid"}`.

  A Luhn-valid payment_reference is a real OCR number and rides the structured rail (pain.001 CdtrRefInf SCOR).
  Anything else falls back to the supplier's invoice number as a plain message: a mistyped OCR still reaches the
  supplier as text a human can match, whereas a structured SCOR reference that fails the receiver's OCR check can
  bounce the whole payment. Callers surface the fallback-on-invalid case as a warning (ocr_invalid) so the typo gets
  fixed. The message is the invoice number within the giro message field (giro_message), so every rail sends, stores and
  shows the same text.

  An invoice with neither a valid OCR nor the supplier's number (crm#1039) resolves to no reference at all (None): there is
  nothing the receiver could match the payment to, and the payment file never carries an empty message. The batch leaves
  such an invoice out (reference_missing)."""
  number = giro_message(invoice.get("supplier_invoice_number") or "")
  fallback = {"type": "invoice_number", "value": number} if number else None
  raw = invoice.get("payment_reference")
  raw = js_trim(raw) if isinstance(raw, str) else None
  if raw:
    ocr = digits(raw)
    if luhn.validate_ocr_reference(ocr):
      return {"reference": {"type": "ocr", "value": ocr}, "ocr_invalid": False}
    return {"reference": fallback, "ocr_invalid": True}
  return {"reference": fallback, "ocr_invalid": False}
