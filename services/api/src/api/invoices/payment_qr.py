"""src/lib/invoices/payment-qr.ts (ported early by invoicing.api.01): ONE payment QR code per invoice, chosen here.

Mode: invoices.qr_mode ?? company_settings.invoice_qr_mode ?? 'auto'. auto gives a private customer Swish first, a
business the bank-app code first, then Swish, then the payment link; a customer outside Sweden only ever gets the
payment link. An explicit mode that cannot be printed resolves to none with the reason. Every code encodes what the
invoice still asks for (api.invoices.amount_due); an Autogiro invoice gets none, as a code would invite a second
payment. The company passed in already carries the invoice's payee.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.common.shared_types import INVOICE_QR_MODES
from api.common.zod import js_trim
from api.invoices.amount_due import invoice_amount_due, is_invoice_payable_status
from api.invoices.bank_payment_qr import build_bank_payment_qr_payload
from api.invoices.payment_rows import invoice_autogiro_payer_number, invoice_prints_bankgiro, invoice_prints_plusgiro, invoice_prints_swish
from api.money import from_double
from api.payment_files import service as luhn
from api.transactions.payments.swish import build_swish_qr_payload, is_valid_swish, normalise_swish
from api.vat import service as vat

type InvoiceQrKind = Literal["bank_app", "swish", "payment_link"]

INVOICE_QR_REASONS = (
  "mode_none",
  "not_payable",
  "nothing_due",
  "currency_not_sek",
  "no_printed_giro",
  "no_org_number",
  "invalid_giro",
  "no_invoice_number",
  "incomplete_details",
  "no_swish",
  "invalid_swish",
  "swish_hidden",
  "no_payment_link",
  "partly_paid",
  "foreign_customer",
  # Debited by Autogiro (invoices.autogiro_payer_number): the customer is not asked to pay.
  "autogiro",
)

INVOICE_QR_CAPTIONS: dict[str, dict[str, str]] = {
  "sv": {
    "bank_app": "Skanna med din bankapp",
    "swish": "Skanna för att betala med Swish",
    "payment_link": "Skanna för att betala online",
  },
  "en": {
    "bank_app": "Scan with your banking app",
    "swish": "Scan to pay with Swish",
    "payment_link": "Scan to pay online",
  },
}


@dataclass(frozen=True, slots=True)
class ResolvedInvoicePaymentQr:
  """`kind` None means no code, and `reason` says why; otherwise caption, payload and the amount it asks for."""

  kind: str | None
  mode: str
  caption: str | None = None
  payload: str | None = None
  amount: Decimal | None = None
  reason: str | None = None


@dataclass(frozen=True, slots=True)
class InvoicePdfPaymentQr:
  """The code as the PDF draws it: a PNG data URL (Swish, payment link) or a vector path (bank app)."""

  kind: str
  caption: str
  image_data_url: str | None = None
  vector: Any = None


def _known_mode(value: Any) -> str | None:
  return value if isinstance(value, str) and value in INVOICE_QR_MODES else None


def resolve_invoice_qr_mode(invoice: Mapping[str, Any], company: Mapping[str, Any]) -> str:
  return _known_mode(invoice.get("qr_mode")) or _known_mode(company.get("invoice_qr_mode")) or "auto"


def _is_foreign_customer(customer: Mapping[str, Any] | None) -> bool:
  code = vat.normalize_country_code((customer or {}).get("country"))
  return code is not None and code != "SE"


def _trim(value: Any) -> str:
  return js_trim(value) if isinstance(value, str) else ""


def _bank_app(invoice: Mapping[str, Any], company: Mapping[str, Any], lang: str, amount: float) -> tuple[bool, str]:
  if (invoice.get("currency") or "SEK") != "SEK":
    return False, "currency_not_sek"
  prints_bankgiro = invoice_prints_bankgiro(company)
  prints_plusgiro = invoice_prints_plusgiro(company)
  if not prints_bankgiro and not prints_plusgiro:
    return False, "no_printed_giro"
  valid_giro = (prints_bankgiro and luhn.validate_bankgiro_number(_trim(company.get("bankgiro")))) or (
    prints_plusgiro and luhn.validate_plusgiro_number(_trim(company.get("plusgiro")))
  )
  if not valid_giro:
    return False, "invalid_giro"
  if not _trim(company.get("org_number")):
    return False, "no_org_number"
  if not _trim(invoice.get("invoice_number")):
    return False, "no_invoice_number"
  payload = build_bank_payment_qr_payload(company=company, invoice=invoice, amount_due=amount, lang=lang)
  return (True, payload) if payload else (False, "incomplete_details")


def _swish(invoice: Mapping[str, Any], company: Mapping[str, Any], amount: float) -> tuple[bool, str]:
  if (invoice.get("currency") or "SEK") != "SEK":
    return False, "currency_not_sek"
  number = normalise_swish(company.get("swish"))
  if not number:
    return False, "no_swish"
  if not invoice_prints_swish(company):
    return False, "swish_hidden"
  if not is_valid_swish(number):
    return False, "invalid_swish"
  payload = build_swish_qr_payload(number, amount, invoice.get("invoice_number") or "")
  return (True, payload) if payload else (False, "invalid_swish")


def _payment_link(invoice: Mapping[str, Any]) -> tuple[bool, str]:
  url = _trim(invoice.get("payment_link_url"))
  if not url:
    return False, "no_payment_link"
  if invoice.get("status") == "partially_paid":
    return False, "partly_paid"
  return True, url


def resolve_invoice_payment_qr(
  *, invoice: Mapping[str, Any], company: Mapping[str, Any], customer: Mapping[str, Any] | None, lang: str
) -> ResolvedInvoicePaymentQr:
  """Which code the invoice prints, or why none."""
  mode = resolve_invoice_qr_mode(invoice, company)
  if mode == "none":
    return ResolvedInvoicePaymentQr(kind=None, mode=mode, reason="mode_none")
  if not is_invoice_payable_status(invoice):
    return ResolvedInvoicePaymentQr(kind=None, mode=mode, reason="not_payable")
  if invoice_autogiro_payer_number(invoice):
    return ResolvedInvoicePaymentQr(kind=None, mode=mode, reason="autogiro")
  ore_rounding = company.get("ore_rounding")
  amount = invoice_amount_due(invoice, {"ore_rounding": True if ore_rounding is None else ore_rounding})
  if not (amount > 0):
    return ResolvedInvoicePaymentQr(kind=None, mode=mode, reason="nothing_due")

  def evaluate(kind: str) -> tuple[bool, str]:
    if kind == "bank_app":
      return _bank_app(invoice, company, lang, amount)
    if kind == "swish":
      return _swish(invoice, company, amount)
    return _payment_link(invoice)

  def resolved(kind: str, payload: str) -> ResolvedInvoicePaymentQr:
    return ResolvedInvoicePaymentQr(kind=kind, mode=mode, caption=INVOICE_QR_CAPTIONS[lang][kind], payload=payload, amount=from_double(amount))

  if mode != "auto":
    ok, value = evaluate(mode)
    return resolved(mode, value) if ok else ResolvedInvoicePaymentQr(kind=None, mode=mode, reason=value)

  if _is_foreign_customer(customer):
    ok, value = _payment_link(invoice)
    return resolved("payment_link", value) if ok else ResolvedInvoicePaymentQr(kind=None, mode=mode, reason="foreign_customer")

  is_private = (customer or {}).get("customer_type") == "individual"
  order = ("swish", "bank_app", "payment_link") if is_private else ("bank_app", "swish", "payment_link")
  fallback: str | None = None
  for kind in order:
    ok, value = evaluate(kind)
    if ok:
      return resolved(kind, value)
    if kind == "bank_app":
      fallback = value
  return ResolvedInvoicePaymentQr(kind=None, mode=mode, reason=fallback or "no_printed_giro")


def describe_invoice_payment_qr(qr: ResolvedInvoicePaymentQr) -> str:
  """For logs and the preview header: the kind, or none:<reason>."""
  return qr.kind or f"none:{qr.reason}"
