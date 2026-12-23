"""How far a kronor figure may sit from a foreign document and still be its settlement (port of
src/lib/bookkeeping/fx-settlement.ts).

A EUR invoice paid in full reaches or leaves a SEK account at the bank's rate, never at Riksbanken's mid rate. Read at the
mid rate of the payment day, the converted figure tells a full payment from a part of it, and every door that knows the
payment-day rate reads the answer here. Inside the band the payment settles the whole remainder: 1510 or 2440 clears what
it carries and the difference to the SEK that moved is the realised kursvinst (3960) or kursförlust (7960).

The doors without a payment-day rate (match_batch_allocate, link_invoice_to_voucher, link_supplier_invoice_to_voucher)
settle in full or not at all, so they read fx_deviation_too_large against the booked SEK: a limit on what can be this
document at all, wide enough for the rate to have moved since it was booked. Computed on doubles, as the TS.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.money import Number, from_double, js_math_round, round_ore_double, to_double

FX_FULL_SETTLEMENT_BAND = 0.02
"""How close a payment must come to the remainder to settle it, at the payment-day mid rate: 2 % (Accounted's decision
2026-10-28). The spread and the transfer fee left a full customer payment 0.5 to 1.7 % short in its production."""

FX_SAME_DOCUMENT_LIMIT = 0.1
"""How far a figure may sit from the SEK booked and still be this document at another rate. Outside it the figure is the
wrong document (1 000 kr against a 1 000 EUR remainder), a rättelse of the debt, or a mistyped amount, and booking the gap
on 3960/7960 would call it a kursdifferens."""

type FxSettlementSide = Literal["customer", "supplier"]
"""Which ledger the payment clears: it decides which way the bank's cut runs."""

# The bank's cut runs against whoever moves the money: a receipt arrives short, a payment leaves over. So paying more
# kronor than the mid rate says is what a full supplier payment looks like (a card rate), while receiving more is a
# customer who paid too much.
_OVER_REMAINDER_LIMIT: dict[FxSettlementSide, float] = {"customer": FX_FULL_SETTLEMENT_BAND, "supplier": FX_SAME_DOCUMENT_LIMIT}


@dataclass(frozen=True, slots=True)
class FxSettlement:
  outcome: Literal["settles", "partial", "refused"]
  """settles: the whole remainder. partial: short of the band, a part payment of paid_in_invoice_currency. refused: above
  what the remainder can explain, no invoice owed this."""
  paid_in_invoice_currency: Decimal
  """The payment in the invoice's currency: the remainder when it settles, else kronor / rate to four decimals."""


def fx_settlement_outcome(sek_paid: Number, rate: Number, remaining: Number, side: FxSettlementSide) -> FxSettlement:
  """What `sek_paid` does to a foreign document that has `remaining` left, at the payment-day `rate`. A SEK invoice paid
  from a foreign account reads the same at rate 1."""
  left = to_double(remaining)
  converted = js_math_round((to_double(sek_paid) / to_double(rate)) * 10000) / 10000
  gap = converted - left
  if left <= 0 or gap > left * _OVER_REMAINDER_LIMIT[side]:
    return FxSettlement("refused", from_double(converted))
  if -gap > left * FX_FULL_SETTLEMENT_BAND:
    return FxSettlement("partial", from_double(converted))
  return FxSettlement("settles", from_double(left))


def _to_ore(sek: float) -> float:
  return js_math_round(round_ore_double(sek) * 100)


def fx_deviation_too_large(sek: Number, booked_sek: Number) -> bool:
  """Whether a SEK figure is too far from the SEK booked to be this document at another rate. Counted in whole öre, so the
  edge answers what numeric answered in Accounted's public.fx_deviation_too_large."""
  booked = to_double(booked_sek)
  return _to_ore(abs(to_double(sek) - booked)) > abs(_to_ore(booked)) * FX_SAME_DOCUMENT_LIMIT
