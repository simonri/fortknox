"""The JS number formatting the payment ports share."""

import math
from decimal import ROUND_HALF_UP, Decimal

from api.common.js_json import js_number
from api.money import Number, round_ore_double, to_double


def to_fixed_2(x: float) -> str:
  """JS `Number.prototype.toFixed(2)`: the double's exact value rounded half up to 2 decimals, the sign written
  separately; -0 prints as 0.00, |x| >= 1e21 as String(x)."""
  if not math.isfinite(x) or abs(x) >= 1e21:
    return js_number(x)
  text_ = str(Decimal(abs(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
  return f"-{text_}" if x < 0 else text_


def ore_fixed(amount: Number) -> str:
  """`roundOre(amount).toFixed(2)`."""
  return to_fixed_2(round_ore_double(to_double(amount)))
