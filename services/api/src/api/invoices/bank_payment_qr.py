"""src/lib/invoices/bank-payment-qr.ts (ported early by invoicing.api.01): the bank-app payment QR on the invoice PDF,
UsingQR format specification revision 2 (https://qrkod.info/).

The payload is a JSON object with uqr and tp first; every character outside printable ASCII is written as a JSON \\u
escape (the encoder writes byte mode without an ECI segment). The symbol is node-qrcode's (api.invoices.qr_code):
model 2, byte mode, error correction M, a 4-module quiet zone, drawn as one subpath per horizontal run of dark
modules. See the TS module comment for the format rules this follows.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.common.format import format_org_number
from api.common.js_json import js_stringify
from api.common.zod import js_trim
from api.invoices.amount_due import is_invoice_payable_status
from api.invoices.payment_rows import invoice_ocr_reference, invoice_prints_bankgiro, invoice_prints_plusgiro, invoice_shows_ocr_reference
from api.invoices.qr_code import QrDataTooLongError, create_byte_qr
from api.money import round_ore_double, to_double
from api.payment_files import service as luhn

USINGQR_VERSION = 1
BANK_PAYMENT_QR_QUIET_ZONE = 4

_COMPACT_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})", re.ASCII)
_NOT_PRINTABLE_ASCII = re.compile(r"[^\x20-\x7e]")


def _compact_date(value: str | None) -> str | None:
  match = _COMPACT_DATE.match(value or "")
  return f"{match[1]}{match[2]}{match[3]}" if match else None


def _trimmed(value: Any) -> str | None:
  return js_trim(value) if isinstance(value, str) else None


def _payee_account(company: Mapping[str, Any]) -> dict[str, str] | None:
  bankgiro = _trimmed(company.get("bankgiro"))
  if bankgiro and invoice_prints_bankgiro(company) and luhn.validate_bankgiro_number(bankgiro):
    return {"pt": "BG", "acc": luhn.format_bankgiro_number(bankgiro)}
  plusgiro = _trimmed(company.get("plusgiro"))
  if plusgiro and invoice_prints_plusgiro(company) and luhn.validate_plusgiro_number(plusgiro):
    return {"pt": "PG", "acc": luhn.format_plusgiro_number(plusgiro)}
  return None


def _utf16_escape(match: re.Match[str]) -> str:
  units = match.group().encode("utf-16-be", "surrogatepass")
  return "".join(f"\\u{int.from_bytes(units[i : i + 2], 'big'):04x}" for i in range(0, len(units), 2))


def ascii_json(value: Any) -> str:
  """JSON.stringify with every UTF-16 code unit outside printable ASCII as a lowercase \\u escape."""
  return _NOT_PRINTABLE_ASCII.sub(_utf16_escape, js_stringify(value))


def build_bank_payment_qr_payload(*, company: Mapping[str, Any], invoice: Mapping[str, Any], amount_due: Any, lang: str) -> str | None:
  """The UsingQR payload, or None when the invoice must not carry one."""
  if not is_invoice_payable_status(invoice):
    return None
  if (invoice.get("currency") or "SEK") != "SEK":
    return None
  due = round_ore_double(to_double(amount_due))
  if not (due == due and abs(due) != float("inf")) or due <= 0:
    return None
  name = _trimmed(company.get("company_name"))
  org_number = _trimmed(company.get("org_number"))
  invoice_number = invoice.get("invoice_number")
  due_date = _compact_date(invoice.get("due_date"))
  account = _payee_account(company)
  if not name or not org_number or not (isinstance(invoice_number, str) and js_trim(invoice_number)) or not due_date or not account:
    return None
  reference = invoice_ocr_reference(company, invoice_number) if invoice_shows_ocr_reference(company, lang) else js_trim(invoice_number)
  invoice_date = _compact_date(invoice.get("invoice_date"))
  payload: dict[str, Any] = {"uqr": USINGQR_VERSION, "tp": 1, "nme": name, "cid": format_org_number(org_number), "iref": reference}
  if invoice_date:
    payload["idt"] = invoice_date
  payload.update({"ddt": due_date, "due": due, "pt": account["pt"], "acc": account["acc"]})
  return ascii_json(payload)


@dataclass(frozen=True, slots=True)
class BankPaymentQrSymbol:
  """`size` is the side in modules, quiet zone included; `path` the dark modules as SVG subpaths."""

  size: int
  path: str


def bank_payment_qr_symbol(payload: str) -> BankPaymentQrSymbol | None:
  """The payload as a QR symbol drawn as vector paths, or None when it does not fit a QR code."""
  try:
    # TextEncoder: a lone surrogate is written as U+FFFD.
    well_formed = payload.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    modules = create_byte_qr(well_formed.encode("utf-8"), "M")
  except QrDataTooLongError:
    return None
  size, data = modules.size, modules.data
  q = BANK_PAYMENT_QR_QUIET_ZONE
  parts: list[str] = []
  for row in range(size):
    col = 0
    while col < size:
      if not data[row * size + col]:
        col += 1
        continue
      start = col
      while col < size and data[row * size + col]:
        col += 1
      run = col - start
      parts.append(f"M{start + q} {row + q}h{run}v1h-{run}z")
  return BankPaymentQrSymbol(size=size + 2 * q, path="".join(parts))
