"""When an invoice's own verifikat is posted (port of lib/bookkeeping/booking-mode.ts, #967 "Registrera men bokför
inte").

Inline booking happens only under faktureringsmetoden (accrual) with defer_invoice_booking off. Kontantmetoden
companies never book at issue (they book at payment), and deferred companies book via the explicit "Bokför" routes
(POST /supplier-invoices/{id}/book, POST /invoices/{id}/book) instead.

The payment flows need no gate of their own: both mark-paid paths already route on whether a live journal-entry link
exists, so an invoice that is still unbooked when paid gets the full cash-style entry at payment.

The settings and original rows are the TS's loose objects: a key may be missing, None or any JS value, and the
`||`, `!` and `!!` tests are JS truthiness (api.common.js_error.truthy). `Math.round(x * 100)` runs in doubles.
"""

from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from api.common.js_error import UNDEFINED, truthy
from api.money import Number, js_math_round, to_double

type InvoiceBookingMoment = Literal["issue", "payment", "manual"]
"""'issue': faktureringsmetoden, posted at registration (or send). 'payment': kontantmetoden, posted when the invoice
is paid, as one cash entry with no 2440/1510 leg; wins over the defer flag. 'manual': defer_invoice_booking, posted
by the explicit Bokför step."""

type CashPartialBlockReason = Literal["partial_payment", "previously_partially_paid"]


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


def invoice_booking_moment(settings: Mapping[str, Any] | None) -> InvoiceBookingMoment:
  """When an invoice's own verifikat is posted, for the surfaces that describe it before the user confirms. Derived
  from books_invoices_on_issue so a UI never re-derives it from accounting_method."""
  if books_invoices_on_issue(settings):
    return "issue"
  return "payment" if isinstance(settings, Mapping) and settings.get("accounting_method") == "cash" else "manual"


def cash_partial_block_reason(
  *, invoice_already_booked: bool, accounting_method: str, prior_paid_amount: Number | None, pays_remaining_in_full: bool
) -> CashPartialBlockReason | None:
  """Kontantmetoden guard for the GENERATED payment entries on never-booked invoices.

  createInvoiceCashEntry and createSupplierInvoiceCashEntry always book the FULL invoice (revenue or expense + VAT +
  a full-total settlement leg), so a generated cash entry is only valid when the payment settles the invoice in full
  from a fully unpaid state: a partial payment would declare the whole VAT at once (bokslutsmetoden reports moms at
  payment), and completing a previously part-paid invoice would book the full total a second time on the settlement
  account. Callers reject with INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED (customer) or SI_CASH_PARTIAL_UNSUPPORTED
  (supplier). Invoices already booked at issue are never affected: their payment is a plain clearing entry.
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


def credit_note_needs_journal_entry(accounting_method: str, original: Mapping[str, Any] | None) -> bool:
  """Whether a customer credit note must post a reversing verifikat.

  The test is "did the original reach the ledger", not "which accounting method is configured". Under
  faktureringsmetoden the sale was booked at issue, so the reversal always applies. Under kontantmetoden nothing is
  booked at issue, and skipping the credit note is correct while the invoice is still unpaid; once it has been PAID,
  the payment verifikat already booked the revenue and the utgående moms (26xx, rutorna 10-12), so it must be
  reversed (ML 17 kap: the seller reduces utgående moms in the credit note's period).
  """
  if _method(accounting_method) == "accrual":
    return True
  if original is None or original is UNDEFINED:
    return False
  return (
    truthy(original.get("journal_entry_id")) or original.get("status") == "paid" or truthy(original.get("paid_at")) or _ore_nonzero(original.get("paid_amount"))
  )


def supplier_credit_note_needs_journal_entry(accounting_method: str, original: Mapping[str, Any] | None) -> bool:
  """Whether a supplier credit note must post a reversing verifikat: the mirror of credit_note_needs_journal_entry.

  Under faktureringsmetoden the original was booked at registration, so the reversal always applies. Under
  kontantmetoden the payment verifikat of a PAID invoice already booked the expense and claimed the ingående moms
  (2641, ruta 48); leaving that un-reversed overstates both for as long as the credit stands.
  """
  if _method(accounting_method) == "accrual":
    return True
  if original is None or original is UNDEFINED:
    return False
  return (
    truthy(original.get("registration_journal_entry_id"))
    or truthy(original.get("payment_journal_entry_id"))
    or original.get("status") == "paid"
    or truthy(original.get("paid_at"))
    or _ore_nonzero(original.get("paid_amount"))
  )
