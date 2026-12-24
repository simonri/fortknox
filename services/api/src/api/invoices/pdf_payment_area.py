"""src/lib/invoices/pdf/payment-area.ts (ported early by invoicing.api.01): what the invoice PDF's payment area (zone E)
says, per document type and status. The area has one fixed height on every document that has one; only its words
change, so a paid or cancelled re-render paginates exactly like the original. An Autogiro invoice is headed "Autogiro"
over its payer number, says the amount is debited on the due date while it is unpaid, and never carries a QR code.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from api.common.zod import js_trim
from api.invoices.amount_due import partly_paid_remainder
from api.invoices.payment_qr import InvoicePdfPaymentQr
from api.invoices.payment_rows import INVOICE_AUTOGIRO_TEXT, build_invoice_payment_rows, invoice_autogiro_payer_number
from api.invoices.pdf_parts import bare_label, format_pdf_currency, format_pdf_date
from api.money import to_double


@dataclass(frozen=True, slots=True)
class PdfPaidState:
  kind: str
  paid_amount: float
  remaining_amount: float
  paid_date: str | None


def resolve_pdf_paid_state(invoice: Mapping[str, Any], doc_type: str, is_credit_note: bool, amount_to_pay: Any) -> PdfPaidState | None:
  if is_credit_note or doc_type != "invoice":
    return None
  status = invoice.get("status")
  if status not in ("paid", "partially_paid"):
    return None
  paid = invoice.get("paid_amount")
  paid_amount = to_double(paid) if paid is not None else (to_double(amount_to_pay) if status == "paid" else 0.0)
  remaining = 0.0 if status == "paid" else partly_paid_remainder(invoice, amount_to_pay)
  paid_at = invoice.get("paid_at")
  return PdfPaidState(kind=status, paid_amount=paid_amount, remaining_amount=remaining, paid_date=format_pdf_date(str(paid_at)) if paid_at else None)


PAYMENT_AREA_LABELS: dict[str, dict[str, Any]] = {
  "sv": {
    "kickerPayment": "Betalning",
    "kickerCredit": "Kredit",
    "kickerQuote": "Offert",
    "toPay": "Att betala",
    "remaining": "Kvar att betala",
    "paidSoFar": lambda amount: f"Betalt: {amount}",
    "dueDate": "Förfallodatum",
    "toCredit": "Att kreditera",
    "creditsInvoice": "Avser faktura",
    "quoteTotal": "Summa",
    "validUntil": "Giltig till",
    "quoteContact": "Kontakt",
    "email": "E-post",
    "phone": "Telefon",
    "paid": "Betald",
    "cancelled": "Makulerad, ska inte betalas.",
    "cancelledWithNumber": lambda n: (
      f"Faktura {n} har makulerats. Numret behålls i serien för att hålla nummerföljden obruten enligt ML 17 kap 24§, "
      + "men dokumentet är inte ett giltigt fakturaunderlag."
    ),
    "cancelledNoNumber": "Detta utkast har makulerats och är inte ett giltigt fakturaunderlag.",
    "credited": "Krediterad, ska inte betalas.",
  },
  "en": {
    "kickerPayment": "Payment",
    "kickerCredit": "Credit",
    "kickerQuote": "Quote",
    "toPay": "Total due",
    "remaining": "Balance due",
    "paidSoFar": lambda amount: f"Paid: {amount}",
    "dueDate": "Due date",
    "toCredit": "To credit",
    "creditsInvoice": "Credits invoice",
    "quoteTotal": "Total",
    "validUntil": "Valid until",
    "quoteContact": "Contact",
    "email": "Email",
    "phone": "Phone",
    "paid": "Paid",
    "cancelled": "Void, do not pay.",
    "cancelledWithNumber": lambda n: (
      f"Invoice {n} has been voided. The number is retained in the sequence to keep the numbering unbroken "
      + "(ML 17 kap 24§, Swedish VAT Act), but this document is not a valid invoice."
    ),
    "cancelledNoNumber": "This draft has been voided and is not a valid invoice.",
    "credited": "Credited, do not pay.",
  },
}


@dataclass(frozen=True, slots=True)
class PdfPaymentAreaRow:
  key: str
  label: str
  value: str
  emphasis: bool
  href: str | None = None


@dataclass(frozen=True, slots=True)
class PdfPaymentAreaSlot:
  """kind 'qr' carries `qr`; kind 'paid' carries title, date and amount."""

  kind: str
  qr: InvoicePdfPaymentQr | None = None
  title: str | None = None
  date: str | None = None
  amount: str | None = None


@dataclass(frozen=True, slots=True)
class PdfPaymentArea:
  kicker: str
  amount_label: str
  amount: float
  currency: str
  amount_note: str | None = None
  detail: tuple[str, str] | None = None
  rows: list[PdfPaymentAreaRow] = field(default_factory=list)
  # Headline and text above the rows: in place of them on a cancelled or credited invoice, and the Autogiro heading over
  # the payer number row.
  status: tuple[str, str | None] | None = None
  slot: PdfPaymentAreaSlot | None = None


def document_has_payment_area(doc_type: str, is_credit_note: bool) -> bool:
  if is_credit_note:
    return True
  return doc_type not in ("proforma", "delivery_note")


_LINK_DISPLAY_MAX_CHARS = 40
_SCHEME = re.compile(r"^https?://")
_ACCOUNT_SPACE = re.compile(r"(?<=[\d-]) (?=\d)")


def _short_link(url: str) -> str:
  display = _SCHEME.sub("", url, count=1)
  # UTF-16 length and slice: display text, so a cut astral character is not a concern the TS had either.
  return f"{display[: _LINK_DISPLAY_MAX_CHARS - 3]}..." if len(display) > _LINK_DISPLAY_MAX_CHARS else display


def _display_value(key: str, value: str) -> str:
  if key == "payment_link":
    return _short_link(value)
  if key == "bank_account":
    return _ACCOUNT_SPACE.sub("\u00a0", value)
  return value


def _clean(value: Any) -> str | None:
  if not isinstance(value, str):
    return None
  trimmed = js_trim(value)
  return trimmed or None


def build_pdf_payment_area(
  *,
  invoice: Mapping[str, Any],
  company: Mapping[str, Any],
  lang: str,
  doc_type: str,
  is_credit_note: bool,
  amount_to_pay: Any,
  paid_state: PdfPaidState | None,
  original_invoice_number: str | None = None,
  payment_qr: InvoicePdfPaymentQr | None = None,
) -> PdfPaymentArea | None:
  if not document_has_payment_area(doc_type, is_credit_note):
    return None
  a = PAYMENT_AREA_LABELS[lang]
  currency = invoice.get("currency") or "SEK"

  def money(amount: Any) -> str:
    return format_pdf_currency(amount, currency, lang)

  status = invoice.get("status")
  if status == "cancelled" and doc_type == "invoice":
    number = _clean(invoice.get("invoice_number"))
    return PdfPaymentArea(
      kicker=a["kickerCredit"] if is_credit_note else a["kickerPayment"],
      amount_label=a["toPay"],
      amount=0.0,
      currency=currency,
      status=(a["cancelled"], a["cancelledWithNumber"](number) if number else a["cancelledNoNumber"]),
    )

  if is_credit_note:
    return PdfPaymentArea(
      kicker=a["kickerCredit"],
      amount_label=a["toCredit"],
      amount=to_double(amount_to_pay),
      currency=currency,
      detail=(a["creditsInvoice"], original_invoice_number) if original_invoice_number else None,
    )

  if doc_type == "quote":
    contacts: list[PdfPaymentAreaRow] = []
    for key, label, value in (
      ("our_reference", a["quoteContact"], invoice.get("our_reference")),
      ("email", a["email"], company.get("email")),
      ("phone", a["phone"], company.get("phone")),
    ):
      v = _clean(value)
      if v:
        contacts.append(PdfPaymentAreaRow(key=key, label=label, value=v, emphasis=False))
    return PdfPaymentArea(
      kicker=a["kickerQuote"],
      amount_label=a["quoteTotal"],
      amount=to_double(amount_to_pay),
      currency=currency,
      detail=(a["validUntil"], format_pdf_date(invoice.get("valid_until") or invoice.get("due_date") or "")),
      rows=contacts,
    )

  if status == "credited":
    return PdfPaymentArea(kicker=a["kickerPayment"], amount_label=a["toPay"], amount=0.0, currency=currency, status=(a["credited"], None))

  rows = [
    PdfPaymentAreaRow(
      key=row.key,
      label=bare_label(row.label),
      value=_display_value(row.key, row.value),
      emphasis=bool(row.emphasis),
      href=row.value if row.key == "payment_link" else None,
    )
    for row in build_invoice_payment_rows(company=company, invoice=invoice, lang=lang)  # type: ignore[arg-type]
  ]
  due_date = (a["dueDate"], format_pdf_date(invoice.get("due_date") or ""))
  autogiro = INVOICE_AUTOGIRO_TEXT[lang] if invoice_autogiro_payer_number(invoice) else None

  if paid_state is not None and paid_state.kind == "paid":
    return PdfPaymentArea(
      kicker=a["kickerPayment"],
      amount_label=a["remaining"],
      amount=0.0,
      currency=currency,
      detail=due_date,
      rows=rows,
      status=(autogiro["heading"], None) if autogiro else None,
      slot=PdfPaymentAreaSlot(kind="paid", title=a["paid"], date=paid_state.paid_date, amount=money(paid_state.paid_amount)),
    )

  autogiro_status = (autogiro["heading"], autogiro["notice"]) if autogiro else None
  # Never a code on an Autogiro invoice, whatever the caller passed.
  qr_slot = PdfPaymentAreaSlot(kind="qr", qr=payment_qr) if payment_qr and not autogiro else None

  if paid_state is not None and paid_state.kind == "partially_paid":
    return PdfPaymentArea(
      kicker=a["kickerPayment"],
      amount_label=a["remaining"],
      amount=paid_state.remaining_amount,
      currency=currency,
      amount_note=a["paidSoFar"](money(paid_state.paid_amount)),
      detail=due_date,
      rows=rows,
      status=autogiro_status,
      slot=qr_slot,
    )

  return PdfPaymentArea(
    kicker=a["kickerPayment"],
    amount_label=a["toPay"],
    amount=to_double(amount_to_pay),
    currency=currency,
    detail=due_date,
    rows=rows,
    status=autogiro_status,
    slot=qr_slot,
  )
