"""Bolagsskatt on a taxable result (IL 65 kap. 10 §), the one computation the bokslut books and the INK2 declaration checks
the booked tax against. Port of src/lib/reports/ink2/corporate-tax.ts, ported early by tax.api.01."""

import math

from api.money import Number, js_math_round, to_double

BOLAGSSKATT_RATE = 0.206
"""20,6 % since beskattningsår starting 2021-01-01."""


def taxable_result_in_whole_tens(taxable_result: Number) -> int:
  """The taxable result rounded down to a whole 10 SEK before the rate is applied (IL 1 kap. 7 §); a loss or zero result
  is 0."""
  return math.floor(max(0.0, to_double(taxable_result)) / 10) * 10


def bolagsskatt_on(taxable_result: Number) -> int:
  """Bolagsskatt in whole kronor on a taxable result."""
  return int(js_math_round(taxable_result_in_whole_tens(taxable_result) * BOLAGSSKATT_RATE))
