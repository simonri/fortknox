"""The clearing verifikat of a customer-invoice payment matched against a bank transaction (port of
lib/bookkeeping/invoice-payment-lines.ts).

Faktureringsmetoden's "Inbetalning kundfaktura": Dr 1930 (what hit the bank, in SEK) / Cr 1510 (the receivable at the
invoice's booking rate), with a 3960/7960 kursdiff line when the two differ and a 3740 öresavrundning line on a pure
SEK settlement a sub-krona off the remaining amount. One builder for the match preview and the commit, so the two
cannot drift. Customer side only: the supplier side has the opposite polarity and lives in match_batch_allocate.

The arithmetic is the TS's, in doubles; the amounts turn Decimal on the way out.
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.accounts import service as currency
from api.bookkeeping.ore_rounding import ore_rounding_line, ore_settlement_residual
from api.common.js_error import js_str
from api.dimensions import service as dimensions
from api.money import from_double, js_math_round, to_double

MATCH_INVOICE_BOOKING_RATE_MISSING = "MATCH_INVOICE_BOOKING_RATE_MISSING"

# The match_batch_allocate RPC's bound (0 < rate < 100000): a rate that far out is as unusable as none.
MAX_PLAUSIBLE_FX_RATE = 100000


def _two_dp(n: float) -> float:
  return js_math_round(n * 100) / 100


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
) -> dict[str, Any]:
  """buildInvoicePaymentClearingLines: {bankSek, arSek, fxDiffSek, oreRoundingSek, lines}.

  - Pure SEK: AR = bank, or the full remaining with a 3740 line for a sub-krona gap.
  - SEK invoice from a foreign account: AR = bank, the invoice rate never read.
  - Foreign invoice settled in its own currency: AR = |tx.amount| x booking rate, kursdiff = AR - bank.
  - Cross-currency with paid_in_invoice_currency: AR = that x booking rate, kursdiff = AR - bank.
  - Cross-currency without it: the full remaining at the booking rate when the bank covers it, else AR = bank and no
    kursdiff (deferred to the final settlement).
  A foreign invoice without a usable booking rate raises InvoiceBookingRateMissingError. fxDiffSek > 0 is a loss
  (Dr 7960), < 0 a gain (Cr 3960), |x| <= 0.005 no line."""
  amount_sek = tx.get("amount_sek")
  bank_sek = _two_dp(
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

  def remaining_foreign() -> float:
    remaining = invoice.get("remaining_amount")
    if remaining is not None:
      return _num(remaining)
    paid = invoice.get("paid_amount")
    return _num(invoice.get("total")) - (_num(paid) if paid is not None else 0.0)

  ore_rounding_sek = 0.0
  if pure_sek:
    remaining_sek = _two_dp(remaining_foreign())
    ore_diff = to_double(ore_settlement_residual(remaining_sek, bank_sek))
    if ore_diff != 0:
      ar_sek = remaining_sek
      ore_rounding_sek = ore_diff
    else:
      ar_sek = bank_sek
    fx_diff_sek = 0.0
  elif not invoice_is_foreign:
    ar_sek = bank_sek
    fx_diff_sek = 0.0
  elif same_currency:
    inv_rate = _require_invoice_booking_rate(invoice.get("exchange_rate"), inv_currency)
    ar_sek = _two_dp(abs(_num(tx.get("amount"))) * inv_rate)
    fx_diff_sek = _two_dp(ar_sek - bank_sek)
  elif paid_in_invoice_currency is not None and _num(paid_in_invoice_currency) > 0:
    inv_rate = _require_invoice_booking_rate(invoice.get("exchange_rate"), inv_currency)
    ar_sek = _two_dp(_num(paid_in_invoice_currency) * inv_rate)
    fx_diff_sek = _two_dp(ar_sek - bank_sek)
  else:
    inv_remaining_foreign = remaining_foreign()
    inv_rate = _require_invoice_booking_rate(invoice.get("exchange_rate"), inv_currency)
    ar_sek_full_remaining = _two_dp(inv_remaining_foreign * inv_rate)
    if bank_sek >= ar_sek_full_remaining - 0.005:
      ar_sek = ar_sek_full_remaining
      fx_diff_sek = _two_dp(ar_sek - bank_sek)
    else:
      ar_sek = bank_sek
      fx_diff_sek = 0.0

  lines: list[dict[str, Any]] = [
    {"account_number": payment_account, "debit_amount": from_double(bank_sek), "credit_amount": Decimal(0), "line_description": description},
    {"account_number": "1510", "debit_amount": Decimal(0), "credit_amount": from_double(ar_sek), "line_description": description},
  ]
  if abs(fx_diff_sek) > 0.005:
    if fx_diff_sek > 0:
      lines.append(
        {"account_number": "7960", "debit_amount": from_double(abs(fx_diff_sek)), "credit_amount": Decimal(0), "line_description": "Valutakursförlust"}
      )
    else:
      lines.append(
        {"account_number": "3960", "debit_amount": Decimal(0), "credit_amount": from_double(abs(fx_diff_sek)), "line_description": "Valutakursvinst"}
      )
  if ore_rounding_sek != 0:
    lines.append(dict(ore_rounding_line(ore_rounding_sek, "customer")))

  return {
    "bankSek": from_double(bank_sek),
    "arSek": from_double(ar_sek),
    "fxDiffSek": from_double(fx_diff_sek),
    "oreRoundingSek": from_double(ore_rounding_sek),
    "lines": lines,
  }


def invoice_match_payment_description(invoice: Mapping[str, Any]) -> str:
  """invoiceMatchPaymentDescription: the verifikat text of a bank-matched customer payment."""
  customer = invoice.get("customer") or {}
  name = customer.get("name") if isinstance(customer, Mapping) else None
  number = js_str(invoice.get("invoice_number"))
  return f"Inbetalning kundfaktura {number}, {name}" if name else f"Inbetalning kundfaktura {number}"


def build_invoice_match_clearing_lines(
  tx: Mapping[str, Any], invoice: Mapping[str, Any], paid_in_invoice_currency: Any, payment_account: str
) -> dict[str, Any]:
  """buildInvoiceMatchClearingLines: {description, lines}, the clearing lines under the payment's description with the
  invoice's dimension bag copied onto every leg (FX and öre lines included)."""
  description = invoice_match_payment_description(invoice)
  lines = build_invoice_payment_clearing_lines(tx, invoice, description, paid_in_invoice_currency, payment_account)["lines"]
  bag = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))
  if bag:
    for line in lines:
      line["dimensions"] = dict(bag)
  return {"description": description, "lines": lines}
