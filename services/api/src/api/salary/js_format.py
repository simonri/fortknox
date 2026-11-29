"""JS number formatting the salary texts print with: `Number.prototype.toFixed` on the double's exact value."""

import math
from decimal import ROUND_HALF_UP, Decimal

from api.common.js_json import js_number


def js_to_fixed(value: float, digits: int) -> str:
  """`x.toFixed(digits)`: the exact binary value rounded half away from zero (a half rounds up in magnitude, unlike
  Python's format, which rounds it to even); -0 prints without its sign, |x| >= 1e21 as String(x)."""
  if math.isnan(value):
    return "NaN"
  if math.isinf(value):
    return "Infinity" if value > 0 else "-Infinity"
  if abs(value) >= 1e21:
    return js_number(value)
  if value == 0:
    value = 0.0
  quantized = Decimal(value).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
  return f"{quantized:f}"
