"""src/lib/invoices/pdf-filename.ts (ported early by invoicing.api.01): descriptive, cross-platform-safe PDF filenames
for an invoice document and for the betalningsbekräftelse.

Lengths are counted in code points (`Array.from`) and the whole name is held to 255 UTF-8 bytes, as in the TS.
"""

import re
import unicodedata

from api.common.zod import js_trim

_MAX_NAME_PART_LENGTH = 60
_MAX_NUMBER_PART_LENGTH = 40
_MAX_FILENAME_BYTES = 255

_UNSAFE = re.compile(r'[\u0000-\u001f\u007f<>:"/\\|?*]+')
# JS \s.
_WS_CLASS = r"\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_WS_RUN = re.compile(f"[{_WS_CLASS}]+")
_TRAILING_DOTS_SPACES = re.compile(r"[ .]+$")
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _safe_part(value: str | None, fallback: str, max_length: int) -> str:
  # toWellFormed(): a lone surrogate becomes U+FFFD.
  normalized = _LONE_SURROGATE.sub(chr(0xFFFD), value or "")
  normalized = unicodedata.normalize("NFC", normalized)
  normalized = _UNSAFE.sub(" ", normalized)
  normalized = _WS_RUN.sub(" ", normalized)
  normalized = _TRAILING_DOTS_SPACES.sub("", normalized)
  normalized = js_trim(normalized)
  if not normalized:
    return fallback
  return _TRAILING_DOTS_SPACES.sub("", normalized[:max_length]) or fallback


def _document_label(document_type: str, is_credit_note: bool) -> str:
  if is_credit_note:
    return "Kreditfaktura"
  if document_type == "proforma":
    return "Proformafaktura"
  if document_type == "quote":
    return "Offert"
  if document_type == "delivery_note":
    return "Följesedel"
  return "Faktura"


def _utf8_len(value: str) -> int:
  return len(value.encode("utf-8"))


def _fit_filename(company_name: str, customer_name: str, suffix: str) -> str:
  company = list(company_name)
  customer = list(customer_name)

  def build() -> str:
    return f"{''.join(company)} x {''.join(customer)} {suffix}"

  while _utf8_len(build()) > _MAX_FILENAME_BYTES and (len(company) > 1 or len(customer) > 1):
    if _utf8_len("".join(company)) >= _utf8_len("".join(customer)) and len(company) > 1:
      company.pop()
    elif len(customer) > 1:
      customer.pop()
    else:
      company.pop()
  return build()


def invoice_pdf_filename(
  *,
  company_name: str | None = None,
  customer_name: str | None = None,
  invoice_number: str | None = None,
  invoice_id: str | None = None,
  invoice_date: str | None = None,
  document_type: str | None = "invoice",
  is_credit_note: bool = False,
) -> str:
  """`Säljare AB x Kund AB Faktura nr 2621 20260721.pdf`."""
  company = _safe_part(company_name, "Företag", _MAX_NAME_PART_LENGTH)
  customer = _safe_part(customer_name, "Kund", _MAX_NAME_PART_LENGTH)
  label = _document_label(document_type or "invoice", is_credit_note)
  if invoice_number:
    number = f"nr {_safe_part(invoice_number, 'okänd', _MAX_NUMBER_PART_LENGTH)}"
  else:
    number = f"utkast-{_safe_part(invoice_id[:8] if invoice_id is not None else None, 'utan-nummer', _MAX_NUMBER_PART_LENGTH)}"
  compact_date = re.sub(r"[^0-9]", "", invoice_date or "")[:8]
  suffix = " ".join(part for part in (label, number, compact_date) if part) + ".pdf"
  return _fit_filename(company, customer, suffix)


def payment_confirmation_pdf_filename(invoice_number: str | None) -> str:
  """`Betalningsbekraftelse-2621.pdf`: ASCII on purpose, it travels as an email attachment."""
  number = _WS_RUN.sub("-", _safe_part(invoice_number, "okand", _MAX_NUMBER_PART_LENGTH))
  return f"Betalningsbekraftelse-{number}.pdf"
