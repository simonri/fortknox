"""When an invoice's own verifikat is posted (port of lib/bookkeeping/booking-mode.ts, #967 "Registrera men bokför
inte").

Inline booking happens only under faktureringsmetoden (accrual) with defer_invoice_booking off. Kontantmetoden
companies never book at issue (they book at payment), and deferred companies book via the explicit "Bokför" routes
(POST /supplier-invoices/{id}/book, POST /invoices/{id}/book) instead.

The payment flows route on whether a live journal-entry link exists, but only kontantmetoden books the whole invoice at
payment. Under faktureringsmetoden a payment is a clearing (2440 or 1510), so an invoice still unbooked when it is
settled is booked first through the Bokför step: a supplier invoice's registration (registration-first.ts), a customer
invoice's sale (sale-first.ts).

The settings and original rows are the TS's loose objects: a key may be missing, None or any JS value, and the
`||`, `!` and `!!` tests are JS truthiness (api.common.js_error.truthy). `Math.round(x * 100)` runs in doubles.
"""

import re
from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from api.bookkeeping.vat_entries import supplier_invoice_reverse_charge_kind
from api.common.js_error import UNDEFINED, truthy
from api.money import ORE_TOLERANCE, Number, js_math_round, to_double

type InvoiceBookingMoment = Literal["issue", "payment", "manual"]
"""'issue': faktureringsmetoden, posted at registration (or send). 'payment': kontantmetoden, posted when the invoice
is paid, as one cash entry with no 2440/1510 leg; wins over the defer flag. 'manual': defer_invoice_booking, posted
by the explicit Bokför step."""

type CashPartialBlockReason = Literal["partial_payment", "previously_partially_paid"]

type CashProRataUnsupportedReason = Literal["foreign_currency", "tax_deduction"]
"""'foreign_currency': the cash entry converts at the invoice's booking rate while each installment arrives at its own
rate. 'tax_deduction': on a ROT/RUT or grön teknik invoice the customer pays only their share and Skatteverket pays the
deduction later (1513)."""


class BookingSettings(TypedDict):
  accounting_method: NotRequired[str | None]
  defer_invoice_booking: NotRequired[bool | None]


class CustomerCreditNoteOriginal(TypedDict):
  """The booked-ness signals on a customer invoice being credited."""

  journal_entry_id: NotRequired[str | None]
  """Set once the sale reached the ledger, at issue or at payment."""
  status: NotRequired[str | None]
  paid_at: NotRequired[str | None]
  paid_amount: NotRequired[Number | None]


class SupplierCreditNoteOriginal(TypedDict):
  """The booked-ness signals on a supplier invoice being credited."""

  registration_journal_entry_id: NotRequired[str | None]
  """Set when the invoice was booked at registration (faktureringsmetoden)."""
  payment_journal_entry_id: NotRequired[str | None]
  """Set when the invoice was booked at payment (kontantmetoden)."""
  status: NotRequired[str | None]
  paid_at: NotRequired[str | None]
  paid_amount: NotRequired[Number | None]


def _method(accounting_method: Any) -> Any:
  """`accountingMethod || 'accrual'`."""
  return accounting_method if truthy(accounting_method) else "accrual"


def _ore_nonzero(amount: Any) -> bool:
  """`Math.round(Math.abs(amount ?? 0) * 100) !== 0` (the abs is harmless where the TS left it out: only zero-ness
  is tested and Math.round(-x) is zero exactly when Math.round(x) is)."""
  value = 0.0 if amount is None or amount is UNDEFINED else to_double(amount)
  return js_math_round(abs(value) * 100) != 0


def books_invoices_on_issue(settings: Mapping[str, Any] | None) -> bool:
  """Whether issuing an invoice books it inline. No settings row matches the historical default (accrual, book at
  issue)."""
  if settings is None or settings is UNDEFINED:
    return True
  return _method(settings.get("accounting_method")) == "accrual" and not truthy(settings.get("defer_invoice_booking"))


def issue_books_document(document: Mapping[str, Any], settings: Mapping[str, Any] | None) -> bool:
  """Whether issuing THIS customer document (send or mark sent) posts its own verifikat. Only a faktura books at issue:
  a proforma, an offert and a följesedel are marked sent without one in every accounting method. One rule for the issue
  step and the send dialog, so the dialog never promises a booking for a quote (crm#1202). Credit notes have their own
  rule (credit_note_needs_journal_entry)."""
  document_type = document.get("document_type")
  return (not truthy(document_type) or document_type == "invoice") and books_invoices_on_issue(settings)


def invoice_booking_moment(settings: Mapping[str, Any] | None) -> InvoiceBookingMoment:
  """When an invoice's own verifikat is posted, for the surfaces that describe it before the user confirms. Derived
  from books_invoices_on_issue so a UI never re-derives it from accounting_method."""
  if books_invoices_on_issue(settings):
    return "issue"
  return "payment" if isinstance(settings, Mapping) and settings.get("accounting_method") == "cash" else "manual"


def supplier_invoice_booking_moment(company_moment: InvoiceBookingMoment, invoice: Mapping[str, Any], supplier_type: str | None) -> InvoiceBookingMoment:
  """When THIS supplier invoice's registration verifikat is posted, from the company's moment: the same, except that a
  unionsinternt förvärv av varor is booked at registration under kontantmetoden too.

  ML 2023:200 7 kap. 26 and 40 §§ put the output and the input moms of an EU goods acquisition in the period in which
  the invoice is issued, at the latest the period holding the 15th of the month after the acquisition, whatever method
  the buyer uses: 7 kap. 16 § lets the buyer report reverse charge at payment only under 16 kap. 6 and 8-16 §§ (services
  from abroad, domestic reverse charge), not 16 kap. 17 § (the EU goods acquisition). The invoice is booked whole, dated
  on the invoice date and linked through registration_journal_entry_id, the faktureringsmetod shape the kontantmetod
  year-end carry already uses: every payment, credit and cut-off door routes on that link, so the payment clears 2440
  and nothing is booked twice. BFL 5 kap. 2 § only allows a kontantmetod company to wait for the payment; it never
  requires it. EU services keep the company's moment."""
  if company_moment == "payment" and _is_eu_goods_acquisition(invoice, supplier_type):
    return "issue"
  return company_moment


def supplier_invoice_registration_date(invoice: Mapping[str, Any], supplier_type: str | None) -> str:
  """The date THIS supplier invoice's registration verifikat is dated: the invoice date, except that an EU goods
  acquisition is dated no later than the 15th of the month after its delivery.

  ML 2023:200 7 kap. 26 § reports the output moms of a unionsinternt förvärv av varor for the period in which the invoice
  is issued, but at the latest for the period holding the 15th day of the month after the month the
  beskattningsgrundande händelse occurred, which 7 kap. 12 § puts at the acquisition (the delivery); 7 kap. 40 § deducts
  the input moms in the same period. Without a delivery_date the invoice date is all there is to go by. One rule for
  every door, under both methods: the registration builder dates the verifikat by it and the doors check the period
  lock on it."""
  invoice_date: str = invoice["invoice_date"]
  delivery_date = invoice.get("delivery_date")
  if not delivery_date or not _is_eu_goods_acquisition(invoice, supplier_type):
    return invoice_date
  latest = _fifteenth_of_following_month(delivery_date)
  return latest if latest is not None and latest < invoice_date else invoice_date


def _fifteenth_of_following_month(date: str) -> str | None:
  """YYYY-MM-15 of the month after a YYYY-MM-DD date, or None for any other shape."""
  match = re.match(r"([0-9]{4})-([0-9]{2})-[0-9]{2}", date)
  if match is None:
    return None
  year, month = int(match[1]), int(match[2])
  if month < 1 or month > 12:
    return None
  return f"{year + 1}-01-15" if month == 12 else f"{year}-{month + 1:02d}-15"


def supplier_invoice_books_on_registration(settings: Mapping[str, Any] | None, invoice: Mapping[str, Any], supplier_type: str | None) -> bool:
  """Whether registering this supplier invoice posts its verifikat now (supplier_invoice_booking_moment)."""
  return supplier_invoice_booking_moment(invoice_booking_moment(settings), invoice, supplier_type) == "issue"


def _is_eu_goods_acquisition(invoice: Mapping[str, Any], supplier_type: str | None) -> bool:
  """A unionsinternt förvärv av varor (ruta 20): the kind the invoice's reverse charge books, by the rule every builder
  of its lines reads."""
  return (
    invoice.get("reverse_charge") is True
    and supplier_type == "eu_business"
    and supplier_invoice_reverse_charge_kind("eu_business", invoice.get("reverse_charge_kind")) == "eu_goods"
  )


def cash_partial_block_reason(
  *, invoice_already_booked: bool, accounting_method: str, prior_paid_amount: Number | None, pays_remaining_in_full: bool
) -> CashPartialBlockReason | None:
  """Kontantmetoden guard for the GENERATED payment entries on never-booked invoices.

  createInvoiceCashEntry and createSupplierInvoiceCashEntry always book the FULL invoice (revenue or expense + VAT +
  a full-total settlement leg), so a generated cash entry is only valid when the payment settles the invoice in full
  from a fully unpaid state: a partial payment would declare the whole VAT at once (bokslutsmetoden reports moms at
  payment), and completing a previously part-paid invoice would book the full total a second time on the settlement
  account. Callers reject with INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED (customer) or SI_CASH_PARTIAL_UNSUPPORTED
  (supplier). The one exception is the customer settlement service while CASH_PARTIAL_PAYMENTS_ENABLED is set: for the
  shapes cash_pro_rata_unsupported_reason accepts, it books the payment with the pro-rata builder instead of refusing.
  Every other door still refuses, so a non-None result here never means "book the full cash entry". Invoices already
  booked at issue are never affected: their payment is a plain clearing entry.
  """
  if truthy(invoice_already_booked):
    return None
  if _method(accounting_method) != "cash":
    return None
  if not truthy(pays_remaining_in_full):
    return "partial_payment"
  prior = 0.0 if prior_paid_amount is None or prior_paid_amount is UNDEFINED else to_double(prior_paid_amount)
  if js_math_round(prior * 100) != 0:
    return "previously_partially_paid"
  return None


def cash_pro_rata_unsupported_reason(invoice: Mapping[str, Any]) -> CashProRataUnsupportedReason | None:
  """Why the pro-rata kontantmetoden builder cannot split a payment of this never-booked customer invoice, or None when
  it can. Splitting a foreign invoice needs a per-installment kursdiff rule the builder does not have, and when the 1513
  leg and its revenue belong to a customer installment is a question for the accountant, so both stay whole-payment
  only."""
  currency = invoice.get("currency")
  if truthy(currency) and currency != "SEK":
    return "foreign_currency"
  if abs(to_double(invoice.get("deduction_total") or 0)) > float(ORE_TOLERANCE):
    return "tax_deduction"
  if any(truthy(item.get("deduction_type")) for item in invoice.get("items") or []):
    return "tax_deduction"
  return None


def credit_note_needs_journal_entry(accounting_method: str, original: Mapping[str, Any] | None) -> bool:
  """Whether a customer credit note must post a reversing verifikat.

  The test is "did the original reach the ledger", not "which accounting method is configured". Under
  faktureringsmetoden the sale was booked at issue, so the reversal always applies; a deferred original that is still
  unbooked is booked first (credit_books_original_first), so it applies there too. Under kontantmetoden nothing is
  booked at issue, and skipping the credit note is correct while the invoice is still unpaid; once it has been PAID,
  the payment verifikat already booked the revenue and the utgående moms (26xx, rutorna 10-12), so it must be
  reversed (ML 17 kap: the seller reduces utgående moms in the credit note's period).
  """
  if _method(accounting_method) == "accrual":
    return True
  return _customer_original_reached_ledger(original)


def _customer_original_reached_ledger(original: Mapping[str, Any] | None) -> bool:
  """Whether the customer invoice's sale is in the ledger: its own verifikat is linked, or it was paid with no verifikat
  of its own. Under kontantmetoden that payment booked the full cash-style entry. A deferring company's payment books the
  sale first (sale-first.ts), so its paid invoices carry the link; one paid before that rule got only the 1510 clearing,
  which needs a rättelse, not a second sale here."""
  if original is None or original is UNDEFINED:
    return False
  return (
    truthy(original.get("journal_entry_id")) or original.get("status") == "paid" or truthy(original.get("paid_at")) or _ore_nonzero(original.get("paid_amount"))
  )


def credit_books_original_first(settings: Mapping[str, Any] | None, original: Mapping[str, Any] | None) -> bool:
  """Whether crediting this customer invoice must first book the original's own verifikat (accounted#45).

  Under faktureringsmetoden with defer_invoice_booking (#967) an invoice is sent without a verifikat and booked later by
  the explicit Bokför step. The sent invoice and its kreditfaktura are both affärshändelser that must be bokförda (BFL 5
  kap 1-2 §§), and the credit verifikat is the mirror of the original's (ML 17 kap 22-23 §§). Reversing a sale the books
  never recorded would understate revenue and utgående moms, and afterwards the original could not be booked at all. So
  the credit books the original first through the same Bokför step, then posts its own reversal.

  Deferred companies only: there a missing link is what "unbooked" means. A company that books at issue can hold
  unlinked originals whose sale is in the ledger through migrated or SIE-imported verifikat, and booking those again
  would double the revenue. Kontantmetoden books the sale at payment, never here."""
  if original is None or original is UNDEFINED or invoice_booking_moment(settings) != "manual":
    return False
  return not _customer_original_reached_ledger(original)


def supplier_credit_note_needs_journal_entry(accounting_method: str, original: Mapping[str, Any] | None) -> bool:
  """Whether a supplier credit note must post a reversing verifikat: the mirror of credit_note_needs_journal_entry.

  Under faktureringsmetoden the original was booked at registration, so the reversal always applies; a deferred original
  that is still unbooked is booked first (supplier_credit_books_original_first), so it applies there too. Under
  kontantmetoden the payment verifikat of a PAID invoice already booked the expense and claimed the ingående moms
  (2641, ruta 48); leaving that un-reversed overstates both for as long as the credit stands.
  """
  if _method(accounting_method) == "accrual":
    return True
  return _supplier_original_reached_ledger(original)


def _supplier_original_reached_ledger(original: Mapping[str, Any] | None) -> bool:
  """Whether the supplier invoice's cost is in the ledger: its registration verifikat is linked, or a payment reached it.
  Under kontantmetoden that payment booked the whole invoice; a deferring company's payment books the registration first
  (registration-first.ts), so a paid invoice without the link predates that rule and needs a rättelse, not a second
  registration here."""
  if original is None or original is UNDEFINED:
    return False
  return (
    truthy(original.get("registration_journal_entry_id"))
    or truthy(original.get("payment_journal_entry_id"))
    or original.get("status") == "paid"
    or truthy(original.get("paid_at"))
    or _ore_nonzero(original.get("paid_amount"))
  )


def supplier_credit_books_original_first(settings: Mapping[str, Any] | None, original: Mapping[str, Any] | None) -> bool:
  """Whether crediting this supplier invoice must first book its registration verifikat (accounted#58, the supplier twin
  of credit_books_original_first).

  A reversal of a cost the books never recorded would understate the cost and ruta 48, and the original could never be
  booked afterwards (it is credited). Deferring companies only: a company that books at registration can hold unlinked
  originals whose cost is in the ledger through migrated or SIE-imported verifikat, and booking those again would double
  the cost. Kontantmetoden books the invoice at payment, never here."""
  if original is None or original is UNDEFINED or invoice_booking_moment(settings) != "manual":
    return False
  return not _supplier_original_reached_ledger(original)
