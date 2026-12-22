"""The clearing verifikat of a customer-invoice payment matched against a bank transaction (port of
lib/bookkeeping/invoice-payment-lines.ts).

Faktureringsmetoden's "Inbetalning kundfaktura": Dr 1930 (what hit the bank, in SEK) / Cr 1510 (the receivable at the
invoice's booking rate), with a 3960/7960 kursdiff line when the two differ and a 3740 öresavrundning line on a pure
SEK settlement a sub-krona off the remaining amount, the excess on the customer's overpayment account or a payment
provider's fee when the caller names one. One builder for the match preview and the commit, so the two
cannot drift. Customer side only: the supplier side has the opposite polarity and lives in match_batch_allocate.

The arithmetic is the TS's, in doubles; the amounts turn Decimal on the way out.
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.accounts import service as currency
from api.bookkeeping.ledger_carried_sek import cleared_sek
from api.bookkeeping.ore_rounding import booked_ore_rounding, fx_difference_line, ore_rounding_line, ore_settlement_residual
from api.bookkeeping.overpayment import overpayment_allowed, overpayment_excess, overpayment_line
from api.bookkeeping.payment_fee import payment_fee_allowed, payment_fee_line, payment_fee_shortfall
from api.common.js_error import js_str
from api.dimensions import service as dimensions
from api.money import equal_ore, from_double, round_ore, round_ore_double, to_double

MATCH_INVOICE_BOOKING_RATE_MISSING = "MATCH_INVOICE_BOOKING_RATE_MISSING"

# The match_batch_allocate RPC's bound (0 < rate < 100000): a rate that far out is as unusable as none.
MAX_PLAUSIBLE_FX_RATE = 100000


def _num(value: Any) -> float:
  return 0.0 if value is None else to_double(value)


class InvoiceBookingRateMissingError(Exception):
  """A payment settles a foreign-currency invoice whose SEK value was never established: the kursvinst/kursförlust is
  not computable, so the payment is refused instead of inventing one."""

  code = MATCH_INVOICE_BOOKING_RATE_MISSING

  def __init__(self, invoice_currency: str, exchange_rate: Any) -> None:
    rate_text = "null" if exchange_rate is None else js_str(exchange_rate)
    super().__init__(
      f"Invoice is denominated in {invoice_currency} but carries no usable booking exchange rate (exchange_rate={rate_text}). "
      + "The FX difference on settlement cannot be computed without the rate the receivable was booked at."
    )
    self.invoice_currency = invoice_currency
    self.exchange_rate = exchange_rate
    self.code = MATCH_INVOICE_BOOKING_RATE_MISSING  # type: ignore[misc]
    self.name = "InvoiceBookingRateMissingError"


def _require_invoice_booking_rate(exchange_rate: Any, invoice_currency: str) -> float:
  """The invoice's booking rate, or InvoiceBookingRateMissingError (null, non-finite, <= 0 or implausibly large)."""
  rate = None if exchange_rate is None else to_double(exchange_rate)
  if rate is None or not math.isfinite(rate) or rate <= 0 or rate >= MAX_PLAUSIBLE_FX_RATE:
    raise InvoiceBookingRateMissingError(invoice_currency, exchange_rate)
  return rate


def build_invoice_payment_clearing_lines(
  tx: Mapping[str, Any],
  invoice: Mapping[str, Any],
  description: str,
  paid_in_invoice_currency: Any = None,
  payment_account: str = "1930",
  overpayment_account: str | None = None,
  fee_account: str | None = None,
) -> dict[str, Any]:
  """buildInvoicePaymentClearingLines: {bankSek, arSek, fxDiffSek, oreRoundingSek, overpaymentSek, feeSek, lines}.

  - Pure SEK: AR = bank, or the full remaining with a 3740 line for a sub-krona gap, with the excess on
    `overpayment_account` (a krona or more above, overpayment.py) or with the shortfall on `fee_account` (a krona or
    more below, payment_fee.py). When the issue verifikat already booked the öresavrundning (booked_ore_rounding), a
    settlement in full clears what 1510 carries and 3740 takes only the rest.
  - SEK invoice from a foreign account: AR = bank, the invoice rate never read.
  - Foreign invoice settled in its own currency: AR = what 1510 carries for |tx.amount| (cleared_sek), kursdiff = AR - bank.
  - Cross-currency with paid_in_invoice_currency: AR = what 1510 carries for that, kursdiff = AR - bank.
  - Cross-currency without it: what 1510 carries for the full remaining when the bank covers it, else AR = bank and no
    kursdiff (deferred to the final settlement).
  invoice["carried_sek"] is what 1510 carries (None: the booking rate). The 1510 leg of a foreign invoice also carries
  the units it clears in the invoice's currency, when they are known (crm#1590).
  A foreign invoice without a usable booking rate raises InvoiceBookingRateMissingError. fxDiffSek > 0 is a loss
  (Dr 7960), < 0 a gain (Cr 3960), |x| <= 0.005 no line."""
  amount_sek = tx.get("amount_sek")
  bank_sek = round_ore_double(
    to_double(
      currency.resolve_sek_amount(
        abs(_num(tx.get("amount"))),
        abs(_num(amount_sek)) if amount_sek is not None else None,
        tx.get("currency"),
        tx.get("exchange_rate"),
      )
    )
  )

  inv_currency = invoice.get("currency")
  same_currency = tx.get("currency") == inv_currency
  invoice_is_foreign = inv_currency != "SEK"
  pure_sek = same_currency and inv_currency == "SEK"

  stored_remaining = invoice.get("remaining_amount")
  remaining = _num(stored_remaining) if stored_remaining is not None else _num(invoice.get("total")) - _num(invoice.get("paid_amount"))
  carried = invoice.get("carried_sek")

  def ar_sek_of(amount: float) -> float:
    """What 1510 gives up for `amount` of the invoice's currency."""
    rate = _require_invoice_booking_rate(invoice.get("exchange_rate"), inv_currency)  # type: ignore[arg-type]
    return to_double(cleared_sek(amount=amount, remaining=remaining, carried=carried, rate=rate))

  ar_in_invoice_currency: float | None = None
  fx_diff_sek = 0.0
  ore_rounding_sek = overpayment_sek = fee_sek = Decimal(0)
  if pure_sek:
    remaining_sek = round_ore_double(remaining)
    ore_diff = ore_settlement_residual(remaining_sek, bank_sek)
    excess = overpayment_excess(remaining_sek, bank_sek)
    shortfall = payment_fee_shortfall(remaining_sek, bank_sek)
    ar_sek = remaining_sek
    if ore_diff != 0:
      ore_rounding_sek = ore_diff
    elif excess != 0 and overpayment_account and overpayment_allowed(overpayment_account, excess):
      overpayment_sek = excess
    elif shortfall != 0 and fee_account and payment_fee_allowed(fee_account, shortfall, remaining_sek):
      fee_sek = shortfall
    else:
      ar_sek = bank_sek
    # The issue verifikat may have booked the öre already (1510 at the rounded "Att betala"): a settlement in full
    # clears what 1510 carries and 3740 takes only the rest. A part payment clears its own kronor.
    issue_ore = to_double(booked_ore_rounding(remaining_sek, carried))
    if issue_ore != 0 and equal_ore(ar_sek, remaining_sek):
      ar_sek = round_ore_double(remaining_sek - issue_ore)
      ore_rounding_sek = round_ore(to_double(ore_rounding_sek) - issue_ore)
  elif not invoice_is_foreign:
    ar_sek = bank_sek
  elif same_currency:
    ar_in_invoice_currency = abs(_num(tx.get("amount")))
    ar_sek = ar_sek_of(ar_in_invoice_currency)
    fx_diff_sek = round_ore_double(ar_sek - bank_sek)
  elif paid_in_invoice_currency is not None and _num(paid_in_invoice_currency) > 0:
    ar_in_invoice_currency = _num(paid_in_invoice_currency)
    ar_sek = ar_sek_of(ar_in_invoice_currency)
    fx_diff_sek = round_ore_double(ar_sek - bank_sek)
  else:
    full_remaining = ar_sek_of(remaining)
    if bank_sek >= full_remaining - 0.005:
      ar_in_invoice_currency = remaining
      ar_sek = full_remaining
      fx_diff_sek = round_ore_double(ar_sek - bank_sek)
    else:
      # A deferred partial: the units these kronor clear are not known.
      ar_sek = bank_sek

  # The bank line's own currency figure is stamped by the engine from the entry's bank_booking_context
  # (with_bank_leg_currency), for every door alike.
  ar_line: dict[str, Any] = {
    "account_number": "1510",
    "debit_amount": Decimal(0),
    "credit_amount": from_double(ar_sek),
    "line_description": description,
  }
  if ar_in_invoice_currency is not None:
    ar_line.update(currency.build_currency_metadata(inv_currency, round_ore(ar_in_invoice_currency), Decimal(str(invoice.get("exchange_rate")))))
  lines: list[dict[str, Any]] = [
    {"account_number": payment_account, "debit_amount": from_double(bank_sek), "credit_amount": Decimal(0), "line_description": description},
    ar_line,
  ]
  if abs(fx_diff_sek) > 0.005:
    # AR above the bank: fewer SEK received than booked, a loss (Dr 7960); below it a gain (Cr 3960).
    lines.append(dict(fx_difference_line(-fx_diff_sek)))
  if ore_rounding_sek != 0:
    lines.append(dict(ore_rounding_line(ore_rounding_sek, "customer")))
  if overpayment_sek != 0 and overpayment_account:
    lines.append(overpayment_line(overpayment_sek, overpayment_account))
  if fee_sek != 0 and fee_account:
    lines.append(payment_fee_line(fee_sek, fee_account))

  return {
    "bankSek": from_double(bank_sek),
    "arSek": from_double(ar_sek),
    "fxDiffSek": from_double(fx_diff_sek),
    "oreRoundingSek": ore_rounding_sek,
    "overpaymentSek": overpayment_sek,
    "feeSek": fee_sek,
    "lines": lines,
  }


def invoice_match_payment_description(invoice: Mapping[str, Any]) -> str:
  """invoiceMatchPaymentDescription: the verifikat text of a bank-matched customer payment."""
  customer = invoice.get("customer") or {}
  name = customer.get("name") if isinstance(customer, Mapping) else None
  number = js_str(invoice.get("invoice_number"))
  return f"Inbetalning kundfaktura {number}, {name}" if name else f"Inbetalning kundfaktura {number}"


def invoice_match_clearing_invoice_of(invoice: Mapping[str, Any], carried_sek: Any) -> dict[str, Any]:
  """invoiceMatchClearingInvoiceOf: the invoice half of build_invoice_match_clearing_lines, read off a stored invoice
  row. One reader, so the booking and its preview cannot drift."""
  return {
    "currency": invoice["currency"],
    "exchange_rate": invoice.get("exchange_rate"),
    "remaining_amount": invoice.get("remaining_amount"),
    "total": invoice["total"],
    "paid_amount": invoice.get("paid_amount"),
    "carried_sek": carried_sek,
    "invoice_number": invoice.get("invoice_number"),
    "customer": invoice.get("customer"),
    "default_dimensions": invoice.get("default_dimensions"),
  }


def build_invoice_match_clearing_lines(
  tx: Mapping[str, Any],
  invoice: Mapping[str, Any],
  paid_in_invoice_currency: Any,
  payment_account: str,
  overpayment_account: str | None = None,
  fee_account: str | None = None,
) -> dict[str, Any]:
  """buildInvoiceMatchClearingLines: {description, lines}, the clearing lines under the payment's description with the
  invoice's dimension bag copied onto every leg (FX and öre lines included)."""
  description = invoice_match_payment_description(invoice)
  lines = build_invoice_payment_clearing_lines(tx, invoice, description, paid_in_invoice_currency, payment_account, overpayment_account, fee_account)["lines"]
  bag = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))
  if bag:
    for line in lines:
      line["dimensions"] = dict(bag)
  return {"description": description, "lines": lines}
