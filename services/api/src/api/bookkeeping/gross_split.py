"""VAT of a net or a VAT-inclusive amount at a rate (lib/bookkeeping/gross-split.ts, bookkeeping.api.14).

Typed stub: netVat, which lib/api/schemas.ts calls at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv), and treatmentForRate, ported early by bookkeeping.delta.17; splitGrossVat, grossVat, HIGHEST_VAT_RATE, maxVatInGross
and vatWithinGrossCeiling ported early by bookkeeping.delta.18 for the bank-row moms; statedVatFitsRate and
rateOfStatedVat ported early by bookkeeping.delta.19 for the counterparty templates' moms reading. It computes on
doubles, as the request schema compares the doubles Zod saw.
"""

import math

from api.money import js_math_round, round_ore_double

_BASIS_POINTS = 10000
_FINER_THAN_A_BASIS_POINT = 1e-6


def net_vat(net: float, rate: float) -> float:
  """round(net x rate) to the öre, half up, in whole öre and basis points; a rate finer than a basis point falls
  back to roundOre(net x rate)."""
  net_ore = js_math_round(round_ore_double(net) * 100)
  bp = js_math_round(rate * _BASIS_POINTS)
  if not (bp > 0) or net_ore == 0:
    return 0.0
  if abs(rate * _BASIS_POINTS - bp) > _FINER_THAN_A_BASIS_POINT:
    return round_ore_double((net_ore / 100) * rate)
  return math.floor((net_ore * bp + _BASIS_POINTS / 2) / _BASIS_POINTS) / 100


def split_gross_vat(gross: float, rate: float) -> tuple[float, float]:
  """splitGrossVat: (vat, net) of a VAT-inclusive amount, the one gross split every booking path and prefill uses.

    vat = gross x rate / (1 + rate), to the nearest öre, an exact half öre up
    net = gross - vat (so net + vat is the gross exactly)

  In whole öre and basis points, so the rounding decides on the exact amount: in floating point 0,42 kr at 12 % is
  0,04499... instead of 4,5 öre and rounded down. The gross is taken to the öre first. A negative gross splits as the
  mirror image of the positive one, so a refund takes back exactly the VAT of its sale. A rate of 0 or less has no VAT."""
  gross_ore = js_math_round(round_ore_double(gross) * 100)
  bp = js_math_round(rate * _BASIS_POINTS)
  if not (bp > 0) or gross_ore == 0:
    return 0.0, gross_ore / 100 + 0.0
  sign = -1 if gross_ore < 0 else 1
  g = abs(gross_ore)
  den = _BASIS_POINTS + bp
  vat_ore = math.floor((2 * g * bp + den) / (2 * den))
  return (sign * vat_ore) / 100 + 0.0, (sign * (g - vat_ore)) / 100 + 0.0


def gross_vat(gross: float, rate: float) -> float:
  """grossVat: the VAT inside a VAT-inclusive amount (split_gross_vat's vat)."""
  return split_gross_vat(gross, rate)[0]


HIGHEST_VAT_RATE = 0.25
"""The highest Swedish VAT rate (ML 2023:200 9 kap. 2 §): no document states more of its gross as moms."""


def max_vat_in_gross(gross: float) -> float:
  """maxVatInGross: the most moms a VAT-inclusive amount can hold, its share at the highest rate (25 % of the net). A
  mixed-rate document holds less, never more."""
  return gross_vat(abs(gross), HIGHEST_VAT_RATE)


def vat_within_gross_ceiling(vat: float, gross: float) -> bool:
  """vatWithinGrossCeiling: whether a document's stated moms can be the moms inside this gross, at most
  max_vat_in_gross, both taken to the öre. The one ceiling for booking "moms enligt underlag": the booking refuses a
  figure above it, and a client asks here before it sends one. Both amounts are in the same currency."""
  return round_ore_double(vat) <= max_vat_in_gross(gross)


# How far a stated VAT may sit from its rate of the net and still be that rate, in kronor.
_STATED_VAT_TOLERANCE_SEK = 1

# The Swedish rates (ML 2023:200 9 kap.) a stated VAT can be read as.
_SWEDISH_RATES = (0.25, 0.12, 0.06)


def stated_vat_fits_rate(stated_vat: float, net: float, rate: float) -> bool:
  """statedVatFitsRate: whether a stated VAT is this rate of the net, within rounding (one krona)."""
  return round_ore_double(abs(stated_vat - net_vat(net, rate))) <= _STATED_VAT_TOLERANCE_SEK


def rate_of_stated_vat(stated_vat: float, net: float) -> float | None:
  """rateOfStatedVat: the Swedish rate a stated VAT is of its net, within rounding; of two that fit, the nearer. None
  when none fits (part of the purchase carries no VAT or another rate's)."""
  if not (stated_vat > 0) or not (net > 0):
    return None
  nearest: float | None = None
  nearest_gap = math.inf
  for rate in _SWEDISH_RATES:
    if not stated_vat_fits_rate(stated_vat, net, rate):
      continue
    gap = abs(stated_vat - net_vat(net, rate))
    if gap < nearest_gap:
      nearest = rate
      nearest_gap = gap
  return nearest


def treatment_for_rate(rate: float) -> str | None:
  """The domestic VAT treatment for a decimal rate (0.25, 0.12, 0.06), or None for any other rate."""
  return {0.25: "standard_25", 0.12: "reduced_12", 0.06: "reduced_6"}.get(rate)
