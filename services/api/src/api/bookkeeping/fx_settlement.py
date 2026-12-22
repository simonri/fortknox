"""How far a kronor figure may sit from a foreign document and still be its settlement (port of
lib/bookkeeping/fx-settlement.ts, ported early by banking.delta.02).

A EUR invoice paid in full reaches or leaves a SEK account at the bank's rate, never at Riksbanken's mid rate. Every door
that knows the payment-day rate reads here whether the payment settles the whole remainder: inside the band 1510 or 2440
clears what it carries and the difference to the SEK that moved is the realised kursvinst (3960) or kursförlust (7960).

The doors without a payment-day rate (match_batch_allocate and the two voucher links) read fx_deviation_too_large against
the booked SEK instead: a limit on what can be this document at all.
"""

from typing import Any, Literal, NamedTuple

from api.money import js_math_round, round_ore_double, to_double

# How close a payment must come to the remainder to settle it, at the payment-day mid rate (decision 2026-10-28, PH 227).
FX_FULL_SETTLEMENT_BAND = 0.02

# How far a figure may sit from the SEK booked and still be this document at another rate.
FX_SAME_DOCUMENT_LIMIT = 0.1

type FxSettlementSide = Literal["customer", "supplier"]
"""Which ledger the payment clears: it decides which way the bank's cut runs."""

# The bank's cut runs against whoever moves the money: a receipt arrives short, a payment leaves over. Paying more than the
# mid rate says is a full supplier payment; receiving more is a customer who paid too much.
_OVER_REMAINDER_LIMIT: dict[str, float] = {"customer": FX_FULL_SETTLEMENT_BAND, "supplier": FX_SAME_DOCUMENT_LIMIT}


class FxSettlement(NamedTuple):
  outcome: Literal["settles", "partial", "refused"]
  # The payment in the invoice's currency: the remainder when it settles, else kronor / rate to four decimals.
  paid_in_invoice_currency: float


def fx_settlement_outcome(sek_paid: Any, rate: Any, remaining: Any, side: FxSettlementSide) -> FxSettlement:
  """What `sek_paid` does to a foreign document that has `remaining` left, at the payment-day `rate`. A SEK invoice paid
  from a foreign account reads the same at rate 1."""
  left = to_double(remaining)
  converted = js_math_round((to_double(sek_paid) / to_double(rate)) * 10000) / 10000
  gap = converted - left
  if left <= 0 or gap > left * _OVER_REMAINDER_LIMIT[side]:
    return FxSettlement("refused", converted)
  if -gap > left * FX_FULL_SETTLEMENT_BAND:
    return FxSettlement("partial", converted)
  return FxSettlement("settles", left)


def _to_ore(sek: float) -> float:
  return js_math_round(round_ore_double(sek) * 100)


def fx_deviation_too_large(sek: Any, booked_sek: Any) -> bool:
  """Whether a SEK figure is too far from the SEK booked to be this document at another rate, counted in whole öre."""
  booked = to_double(booked_sek)
  return _to_ore(abs(to_double(sek) - booked)) > abs(_to_ore(booked)) * FX_SAME_DOCUMENT_LIMIT
