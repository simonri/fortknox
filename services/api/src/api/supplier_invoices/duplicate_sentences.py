"""What the duplicate warnings say about an invoice already registered: where its payment stands, and the invoice that
already carries the payment reference. Port of src/lib/supplier-invoices/duplicate-sentences.ts, for the supplier invoice an
agent stages or an API client registers; the editor has its own copy (apps/web/src/lib/supplier-invoices/
duplicate-sentences.ts).

The texts are the supplier_invoice_editor messages of apps/web/src/messages/{sv,en}.json, which the API image does not
carry, so they are spelled here too; tests/parity/purchasing/test_parity_purchasing_api09.py holds the two equal.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from api.common.format import format_currency, format_date
from api.supplier_invoices.display_figures import supplier_invoice_display_figures
from api.supplier_invoices.duplicate_lookup import RegisteredSupplierInvoice, SupplierInvoiceReferenceReuse


@dataclass(frozen=True, slots=True)
class _Texts:
  invoice: str
  invoice_by_arrival: str
  voucher: str
  reuse: str
  twin: str
  paid: str
  paid_on: str
  in_payment: str
  partly_paid: str
  unpaid: str


_TEXTS: Mapping[Literal["sv", "en"], _Texts] = {
  "sv": _Texts(
    invoice="faktura {number}",
    invoice_by_arrival="fakturan med ankomstnummer {number}",
    voucher=", verifikat {voucher}",
    reuse="Referensen används redan på {invoice} ({date}, {amount}){voucher}.",
    twin="Samma referens, datum och belopp finns redan på {invoice}{voucher}.",
    paid="Den är betald.",
    paid_on="Den är betald {date}.",
    in_payment="Den ligger redan i en betalning.",
    partly_paid="Den är delbetald: {paid} av {total}.",
    unpaid="Den är inte betald.",
  ),
  "en": _Texts(
    invoice="invoice {number}",
    invoice_by_arrival="the invoice with arrival number {number}",
    voucher=", verifikat {voucher}",
    reuse="The reference is already on {invoice} ({date}, {amount}){voucher}.",
    twin="The same reference, date and amount are already on {invoice}{voucher}.",
    paid="It is paid.",
    paid_on="It was paid on {date}.",
    in_payment="It is already in a payment.",
    partly_paid="It is partly paid: {paid} of {total}.",
    unpaid="It is not paid.",
  ),
}


def _to_pay(invoice: RegisteredSupplierInvoice) -> str:
  """The amount the invoice list shows for it (öresavrundning applied)."""
  return format_currency(supplier_invoice_display_figures(invoice)["toPay"], invoice["currency"])


def payment_sentence(locale: Literal["sv", "en"], invoice: RegisteredSupplierInvoice) -> str:
  """Where the named invoice's payment stands, so registering it again is not paying it twice: "Den är betald
  2026-10-28.", "Den ligger redan i en betalning." (registered_invoice_payment)."""
  texts, payment = _TEXTS[locale], invoice["payment"]
  match payment["state"]:
    case "paid":
      paid_at = payment.get("paid_at")
      return texts.paid_on.format(date=format_date(paid_at)) if paid_at else texts.paid
    case "in_payment":
      return texts.in_payment
    case "partially_paid":
      return texts.partly_paid.format(paid=format_currency(payment.get("paid_amount", 0), invoice["currency"]), total=_to_pay(invoice))
    case "unpaid":
      return texts.unpaid


def reused_reference_text(locale: Literal["sv", "en"], reuse: SupplierInvoiceReferenceReuse) -> str:
  """The invoice that already carries the payment reference, named so it can be told from the one being registered (number,
  else ankomstnummer, date, amount and verifikat), and where its payment stands. A twin, the same document again (the same
  date and amount), is named as one."""
  texts = _TEXTS[locale]
  invoice = reuse["twin"] or reuse["invoice"]
  number, voucher = invoice["supplier_invoice_number"], invoice["voucher"]
  # An empty number is named by neither: `kind` reads it as absent, `??` does not.
  name = (texts.invoice if number else texts.invoice_by_arrival).format(number=invoice["arrival_number"] if number is None else number)
  booked_on = texts.voucher.format(voucher=voucher["label"]) if voucher else ""
  if reuse["twin"]:
    sentence = texts.twin.format(invoice=name, voucher=booked_on)
  else:
    sentence = texts.reuse.format(invoice=name, date=format_date(invoice["invoice_date"]), amount=_to_pay(invoice), voucher=booked_on)
  return f"{sentence} {payment_sentence(locale, invoice)}"
