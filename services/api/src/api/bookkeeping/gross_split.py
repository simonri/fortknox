"""VAT of a net amount at a rate (lib/bookkeeping/gross-split.ts, bookkeeping.api.14).

Typed stub: netVat, which lib/api/schemas.ts calls at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv), and treatmentForRate, ported early by bookkeeping.delta.17. It computes on doubles, as the request schema compares the doubles Zod saw.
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


def treatment_for_rate(rate: float) -> str | None:
  """The domestic VAT treatment for a decimal rate (0.25, 0.12, 0.06), or None for any other rate."""
  return {0.25: "standard_25", 0.12: "reduced_12", 0.06: "reduced_6"}.get(rate)
