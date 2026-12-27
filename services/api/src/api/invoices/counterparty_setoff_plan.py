"""Kvittning, planned: whether a customer invoice and a supplier invoice may be set off against each other, for how much, and what
each is left with (port of src/lib/invoices/counterparty-setoff/plan.ts).

Pure: the service previews and refuses with it, and api.parties.setoff_rpc.book_counterparty_setoff checks the same rules again under
its row locks, answering the same codes. The web's SetoffDialog has its own copy of the default amount.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.bookkeeping.ore_rounding import booked_ore_rounding, ore_settlement_residual
from api.currency.currency_utils import is_ledger_currency
from api.invoices.counterparty_setoff_errors import SetoffErrorCode
from api.invoices.matchable_statuses import is_owed_invoice_status
from api.invoices.payment_date import future_payment_date_refusal
from api.money import round_ore

_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class SetoffInvoiceFacts:
  """A customer invoice as the set-off reads it."""

  id: str
  number: str | None
  """The number shown everywhere (invoiceDisplayNumber)."""
  status: str
  document_type: str | None
  credited_invoice_id: str | None
  currency: str | None
  total: Decimal
  remaining: Decimal
  """What the customer still owes, in the invoice currency."""
  paid: Decimal
  deduction_total: Decimal
  invoice_date: str
  due_date: str | None
  booked: bool
  """The invoice's own voucher is on the ledger (a fordran on 151x)."""
  party_id: str | None
  """The canonical party of the invoice's customer; None when it has none."""
  collection_open: bool
  """An open collection case: the provider holds the claim."""
  carried_sek: Decimal | None = None
  """What 151x carries for the invoice when its own verifikat booked the öresavrundning (carried_sek_of): 1510 at the rounded
  "Att betala", the öre on 3740. None when 151x carries the remaining amount."""


@dataclass(frozen=True, slots=True)
class SetoffSupplierInvoiceFacts:
  """A supplier invoice as the set-off reads it."""

  id: str
  number: str | None
  """The supplier's printed number, or None."""
  arrival_number: int | None
  status: str
  is_credit_note: bool
  currency: str | None
  total: Decimal
  remaining: Decimal
  """What the company still owes, in the invoice currency."""
  paid: Decimal
  invoice_date: str
  due_date: str | None
  booked: bool
  """The registration voucher is on the ledger (a skuld on 244x)."""
  party_id: str | None
  payment_in_flight: bool
  """Entered at the bank, in a payment file or in an open payment order."""


type SetoffIneligibleReason = Literal["credit_note", "not_open", "currency", "deduction", "not_booked", "no_party", "collection_open", "payment_in_flight"]

OPEN_SUPPLIER_INVOICE_STATUSES = ("registered", "approved", "overdue", "partially_paid")


def customer_invoice_ineligibility(invoice: SetoffInvoiceFacts) -> SetoffIneligibleReason | None:
  """Why a customer invoice cannot be set off, or None when it can."""
  if (invoice.document_type if invoice.document_type is not None else "invoice") != "invoice" or invoice.credited_invoice_id:
    return "credit_note"
  if not is_owed_invoice_status(invoice.status) or not invoice.remaining > 0:
    return "not_open"
  if not is_ledger_currency(invoice.currency):
    return "currency"
  if invoice.deduction_total > 0:
    return "deduction"
  if not invoice.booked:
    return "not_booked"
  if not invoice.party_id:
    return "no_party"
  return "collection_open" if invoice.collection_open else None


def supplier_invoice_ineligibility(invoice: SetoffSupplierInvoiceFacts) -> SetoffIneligibleReason | None:
  """Why a supplier invoice cannot be set off, or None when it can."""
  if invoice.is_credit_note:
    return "credit_note"
  if invoice.status not in OPEN_SUPPLIER_INVOICE_STATUSES or not invoice.remaining > 0:
    return "not_open"
  if not is_ledger_currency(invoice.currency):
    return "currency"
  if not invoice.booked:
    return "not_booked"
  if not invoice.party_id:
    return "no_party"
  return "payment_in_flight" if invoice.payment_in_flight else None


_CUSTOMER_REASON_CODE: dict[SetoffIneligibleReason, SetoffErrorCode] = {
  "credit_note": "SETOFF_INVOICE_NOT_ELIGIBLE",
  "not_open": "SETOFF_INVOICE_NOT_OPEN",
  "currency": "SETOFF_CURRENCY_UNSUPPORTED",
  "deduction": "SETOFF_DEDUCTION_UNSUPPORTED",
  "not_booked": "SETOFF_INVOICE_NOT_BOOKED",
  "no_party": "SETOFF_NO_PARTY",
  "collection_open": "SETOFF_COLLECTION_OPEN",
  "payment_in_flight": "SETOFF_PAYMENT_IN_FLIGHT",
}
_SUPPLIER_REASON_CODE: dict[SetoffIneligibleReason, SetoffErrorCode] = {
  **_CUSTOMER_REASON_CODE,
  "credit_note": "SETOFF_SUPPLIER_INVOICE_NOT_ELIGIBLE",
  "not_open": "SETOFF_SUPPLIER_INVOICE_NOT_OPEN",
}


def setoff_default_amount(invoice_remaining: Decimal, supplier_invoice_remaining: Decimal) -> Decimal:
  """The amount a set-off of the two takes when none is given: the smaller remaining amount."""
  return round_ore(max(_ZERO, min(invoice_remaining, supplier_invoice_remaining)))


type SettledStatus = Literal["paid", "partially_paid"]


def _status_after(remaining: Decimal) -> SettledStatus:
  """The status an invoice settles to once `remaining` is left."""
  return "paid" if remaining <= 0 else "partially_paid"


@dataclass(frozen=True, slots=True)
class PlannedInvoice:
  id: str
  number: str | None
  remaining_before: Decimal
  remaining_after: Decimal
  status_after: SettledStatus
  applied: Decimal
  """What the set-off clears off the customer invoice: the amount, or the whole remaining amount when the gap is öresavrundning."""
  receivable_cleared: Decimal
  """What the set-off credits 151x: `applied`, less the öre the invoice's own verifikat already booked when the set-off settles it in
  full (booked_ore_rounding), so 151x gives up what it carries."""
  ore_rounding: Decimal
  """The öresavrundning the set-off books on 3740: the gap between the remaining amount and the amount (ore_settlement_residual), less
  what the issue verifikat already booked. > 0 Dr 3740, < 0 Cr 3740, 0 none."""


@dataclass(frozen=True, slots=True)
class PlannedSupplierInvoice:
  id: str
  number: str | None
  arrival_number: int | None
  remaining_before: Decimal
  remaining_after: Decimal
  status_after: SettledStatus


@dataclass(frozen=True, slots=True)
class SetoffNet:
  """What is left between the two once they are set off: `we_pay` when the supplier invoice still has more open, `they_pay` when the
  customer invoice does, `settled` when nothing is left."""

  direction: Literal["we_pay", "they_pay", "settled"]
  amount: Decimal


@dataclass(frozen=True, slots=True)
class SetoffPlan:
  amount: Decimal
  setoff_date: str
  party_id: str
  invoice: PlannedInvoice
  supplier_invoice: PlannedSupplierInvoice
  net: SetoffNet


@dataclass(frozen=True, slots=True)
class SetoffRefusal:
  code: SetoffErrorCode
  details: dict[str, Any] | None = None


def net_direction(net: Decimal) -> Literal["we_pay", "they_pay", "settled"]:
  """Who pays when `net` is what they owe us less what we owe them."""
  return "they_pay" if net > 0 else "we_pay" if net < 0 else "settled"


def plan_setoff(
  *, invoice: SetoffInvoiceFacts, supplier_invoice: SetoffSupplierInvoiceFacts, setoff_date: str, today: str, amount: Decimal | None = None
) -> SetoffPlan | SetoffRefusal:
  """Plan a set-off of `invoice` against `supplier_invoice` for `amount` (the smaller remaining amount when omitted) on `setoff_date`.
  `today` is the Stockholm date: a set-off is never dated in the future."""
  customer_reason = customer_invoice_ineligibility(invoice)
  if customer_reason:
    return SetoffRefusal(_CUSTOMER_REASON_CODE[customer_reason], {"side": "customer", "invoice_id": invoice.id, "reason": customer_reason})
  supplier_reason = supplier_invoice_ineligibility(supplier_invoice)
  if supplier_reason:
    return SetoffRefusal(_SUPPLIER_REASON_CODE[supplier_reason], {"side": "supplier", "supplier_invoice_id": supplier_invoice.id, "reason": supplier_reason})
  if invoice.party_id is None or invoice.party_id != supplier_invoice.party_id:
    return SetoffRefusal("SETOFF_PARTY_MISMATCH")

  invoice_remaining = round_ore(invoice.remaining)
  supplier_remaining = round_ore(supplier_invoice.remaining)
  if amount is None:
    amount = setoff_default_amount(invoice.remaining, supplier_invoice.remaining)
  if not amount.is_finite() or amount <= 0 or round_ore(amount) != amount:
    return SetoffRefusal("SETOFF_INVALID_AMOUNT", {"amount": amount})
  # A set-off within a krona of what the customer invoice still owes settles it in full, the gap on 3740: the rule every payment of a
  # SEK invoice books by, so setting off the rounded "Att betala" of an invoice with öresavrundning leaves no öre open. Only the
  # customer side: a supplier invoice's rounding is an item inside its total.
  ore_rounding = ore_settlement_residual(invoice_remaining, amount)
  if (amount > invoice_remaining and ore_rounding == 0) or amount > supplier_remaining:
    return SetoffRefusal(
      "SETOFF_AMOUNT_EXCEEDS_REMAINING", {"amount": amount, "invoice_remaining": invoice_remaining, "supplier_invoice_remaining": supplier_remaining}
    )

  if future_payment_date_refusal(setoff_date, today):
    return SetoffRefusal("SETOFF_DATE_INVALID", {"reason": "future", "setoff_date": setoff_date})
  if setoff_date < invoice.invoice_date or setoff_date < supplier_invoice.invoice_date:
    return SetoffRefusal("SETOFF_DATE_INVALID", {"reason": "before_invoice", "setoff_date": setoff_date})

  applied = invoice_remaining if ore_rounding != 0 else amount
  # The invoice's own verifikat may have booked the öresavrundning already (1510 at the rounded "Att betala", the öre on 3740). A
  # set-off that settles it in full then clears what 151x carries and 3740 takes only the rest, so the öre are not booked twice and
  # 151x ends at zero: the rule of every settlement door. A part set-off clears its own kronor.
  settles_in_full = ore_rounding != 0 or amount == invoice_remaining
  issue_ore = booked_ore_rounding(invoice_remaining, invoice.carried_sek) if settles_in_full else _ZERO
  invoice_after = round_ore(invoice_remaining - applied)
  supplier_after = round_ore(supplier_remaining - amount)
  net = round_ore(invoice_after - supplier_after)
  return SetoffPlan(
    amount=amount,
    setoff_date=setoff_date,
    party_id=invoice.party_id,
    invoice=PlannedInvoice(
      id=invoice.id,
      number=invoice.number,
      remaining_before=invoice_remaining,
      remaining_after=invoice_after,
      status_after=_status_after(invoice_after),
      applied=applied,
      receivable_cleared=round_ore(applied - issue_ore),
      ore_rounding=round_ore(ore_rounding - issue_ore),
    ),
    supplier_invoice=PlannedSupplierInvoice(
      id=supplier_invoice.id,
      number=supplier_invoice.number,
      arrival_number=supplier_invoice.arrival_number,
      remaining_before=supplier_remaining,
      remaining_after=supplier_after,
      status_after=_status_after(supplier_after),
    ),
    net=SetoffNet(net_direction(net), abs(net)),
  )
