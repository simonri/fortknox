"""src/lib/invoices/payment-rows.ts and ocr-reference.ts (ported early by invoicing.api.01): the payment rows an
invoice prints, ONE list for the PDF payment box, the invoice email and the reminder email.

Rows are computed from what PRINTS, in a fixed priority order, capped at INVOICE_PAYMENT_ROW_LIMIT with exactly one
reference row (the OCR reference when a giro prints on a Swedish invoice, else "Meddelande" / "Reference" with the
invoice number). An Autogiro invoice (invoices.autogiro_payer_number set) asks for no payment at all: Bankgirot debits
the payer, so its one row is the payer number. The caller passes the company with the invoice's payee already applied.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from api.common.zod import js_trim
from api.invoices.payment_accounts import bank_code_label_key
from api.payment_files import service as luhn

SHOW_SWISH_ON_INVOICE = True
INVOICE_PAYMENT_ROW_LIMIT = 7

type Lang = Literal["sv", "en"]


@dataclass(frozen=True, slots=True)
class InvoicePaymentRow:
  """`emphasis` marks the reference the customer copies into the bank (printed bold)."""

  key: str
  label: str
  value: str
  emphasis: bool | None = None


INVOICE_PAYMENT_ROW_LABELS: dict[str, dict[str, str]] = {
  "sv": {
    "bankgiro": "Bankgiro:",
    "plusgiro": "Plusgiro:",
    "bank_account": "Bankkonto:",
    "swish": "Swish:",
    "iban": "IBAN:",
    "bic": "BIC/SWIFT:",
    "routing_number": "Routing number (ABA):",
    "sort_code": "Sort code:",
    "bank_code": "Bankkod:",
    "payment_link": "Betala online:",
    "ocr": "OCR/Referens:",
    "message": "Meddelande:",
    "autogiro": "Betalarnummer:",
  },
  "en": {
    "bankgiro": "Bankgiro:",
    "plusgiro": "Plusgiro:",
    "bank_account": "Bank account:",
    "swish": "Swish:",
    "iban": "IBAN:",
    "bic": "BIC/SWIFT:",
    "routing_number": "Routing number (ABA):",
    "sort_code": "Sort code:",
    "bank_code": "Bank code:",
    "payment_link": "Pay online:",
    "ocr": "Reference:",
    "message": "Reference:",
    "autogiro": "Payer number:",
  },
}


def _clean(value: Any) -> str | None:
  if not isinstance(value, str):
    return None
  return value.strip() or None


def _show(value: Any, default: bool) -> bool:
  """`company.flag ?? default`."""
  return default if value is None else bool(value)


# What an Autogiro invoice says instead of asking to be paid. Bankgirot lets an ordinary invoice be the payer's notice of
# the debit only when it says the amount is debited by Autogiro (Bg Autogiro Användarmanual 3.2.2), so the PDF payment
# area and the invoice email both print this with the payer number row.
INVOICE_AUTOGIRO_TEXT: dict[str, dict[str, str]] = {
  "sv": {"heading": "Autogiro", "notice": "Beloppet dras från ditt konto via Autogiro på förfallodagen."},
  "en": {"heading": "Autogiro", "notice": "The amount is debited from your account by Autogiro on the due date."},
}


def invoice_autogiro_payer_number(invoice: Mapping[str, Any]) -> str | None:
  """The Autogiro payer number an invoice is debited under, or None when the customer pays it (`value?.trim() ||
  null`: a non-string raises TypeError as the TS did)."""
  value = invoice.get("autogiro_payer_number")
  if value is None:
    return None
  if not isinstance(value, str):
    raise TypeError("value?.trim is not a function")
  return js_trim(value) or None


# ── ocr-reference.ts ──


def invoice_prints_bankgiro(company: Mapping[str, Any]) -> bool:
  return bool(_clean(company.get("bankgiro"))) and _show(company.get("invoice_show_bankgiro"), True)


def invoice_prints_plusgiro(company: Mapping[str, Any]) -> bool:
  return bool(_clean(company.get("plusgiro"))) and _show(company.get("invoice_show_plusgiro"), True)


def invoice_shows_ocr_reference(company: Mapping[str, Any], lang: str) -> bool:
  return _show(company.get("invoice_show_ocr"), True) and lang == "sv" and (invoice_prints_bankgiro(company) or invoice_prints_plusgiro(company))


def invoice_ocr_reference(company: Mapping[str, Any], invoice_number: str) -> str:
  """invoiceOcrReference: the invoice number's digits and a Luhn (10-modulen) check digit, with Bankgirot's length digit
  between the two when the company has switched it on (company_settings.invoice_ocr_length_digit). Which form a bankgiro
  accepts is set in the company's agreement with its bank, so the form is the company's to choose. A number the
  length-digit form cannot carry (more than 23 digits) keeps the plain form."""
  if company.get("invoice_ocr_length_digit"):
    with_length = luhn.generate_length_digit_ocr_reference(invoice_number)
    return luhn.generate_ocr_reference(invoice_number) if with_length is None else with_length
  return luhn.generate_ocr_reference(invoice_number)


type InvoicePaymentReferenceType = Literal["ocr", "invoice_number"]


@dataclass(frozen=True, slots=True)
class InvoicePaymentReference:
  """`reference` is what the payer writes with the payment; None while the invoice has no number."""

  type: InvoicePaymentReferenceType
  reference: str | None


def invoice_payment_reference(company: Mapping[str, Any], invoice_number: str | None, lang: str) -> InvoicePaymentReference:
  """invoicePaymentReference: the reference an invoice asks the payer to quote, the OCR reference when the invoice shows
  one, otherwise its number. The one place that chooses between the two. `company` has the invoice's payee applied."""
  number = js_trim(invoice_number or "") or None
  if invoice_shows_ocr_reference(company, lang):
    return InvoicePaymentReference("ocr", invoice_ocr_reference(company, number) if number else None)
  return InvoicePaymentReference("invoice_number", number)


# ── payment-rows.ts ──


def invoice_prints_swish(company: Mapping[str, Any]) -> bool:
  return SHOW_SWISH_ON_INVOICE and bool(_clean(company.get("swish"))) and _show(company.get("invoice_show_swish"), False)


def _bank_account_value(company: Mapping[str, Any]) -> str | None:
  clearing = _clean(company.get("clearing_number"))
  account = _clean(company.get("account_number"))
  number = f"{clearing}-{account}" if clearing and account else _clean(company.get("foreign_account_number"))
  if not number:
    return None
  bank = _clean(company.get("bank_name"))
  return f"{bank}, {number}" if bank else number


def format_swish_for_display(value: str | None) -> str | None:
  """A business number (123) as "123 118 11 89", a mobile number as "070-123 45 67"; anything else as stored."""
  if not value:
    return value
  digits = re.sub(r"\D", "", value)
  if len(digits) != 10:
    return value
  if digits.startswith("123"):
    return f"{digits[:3]} {digits[3:6]} {digits[6:8]} {digits[8:]}"
  if digits.startswith("07"):
    return f"{digits[:3]}-{digits[3:6]} {digits[6:8]} {digits[8:]}"
  return value


def format_iban_for_display(value: str | None) -> str | None:
  if not value:
    return value
  from api.companies.company_helpers import format_iban_groups

  return format_iban_groups(re.sub(r"\s", "", value).upper())


PAYABLE_PAYMENT_ROW_KEYS = frozenset(("bankgiro", "plusgiro", "bank_account", "swish", "iban", "payment_link", "autogiro"))
"""The rows a customer can pay with on their own. The Autogiro row counts: the debit pays the invoice."""


def prints_payable_row(rows: Sequence[Any]) -> bool:
  """Whether the printed rows give the customer a way to pay."""
  return any((row.key if isinstance(row, InvoicePaymentRow) else row["key"]) in PAYABLE_PAYMENT_ROW_KEYS for row in rows)


def build_invoice_payment_rows(*, company: Mapping[str, Any], invoice: Mapping[str, Any], lang: Lang) -> list[InvoicePaymentRow]:
  labels = INVOICE_PAYMENT_ROW_LABELS[lang]
  # Debited by Autogiro: the payer number is the only row, so the invoice never also asks the customer to pay by hand.
  payer_number = invoice_autogiro_payer_number(invoice)
  if payer_number:
    return [InvoicePaymentRow(key="autogiro", label=labels["autogiro"], value=payer_number, emphasis=True)]

  methods: list[InvoicePaymentRow] = []

  def push(key: str, value: str | None) -> None:
    if value:
      methods.append(InvoicePaymentRow(key=key, label=labels[key], value=value))

  push("bankgiro", _clean(company.get("bankgiro")) if invoice_prints_bankgiro(company) else None)
  push("plusgiro", _clean(company.get("plusgiro")) if invoice_prints_plusgiro(company) else None)
  push("bank_account", _bank_account_value(company))
  push("swish", format_swish_for_display(_clean(company.get("swish"))) if invoice_prints_swish(company) else None)
  push("iban", format_iban_for_display(_clean(company.get("iban"))))
  push("bic", _clean(company.get("bic")))
  # Non-IBAN foreign routing: the label names the identifier the customer's bank asks for.
  push(bank_code_label_key(invoice.get("currency") or "SEK"), _clean(company.get("bank_code")))
  push("payment_link", _clean(invoice.get("payment_link_url")))

  asked = invoice_payment_reference(company, invoice.get("invoice_number"), lang)
  key = "ocr" if asked.type == "ocr" else "message"
  reference = InvoicePaymentRow(key=key, label=labels[key], value=asked.reference or "-", emphasis=True)
  return [*methods[: INVOICE_PAYMENT_ROW_LIMIT - 1], reference]
