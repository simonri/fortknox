"""Löneväxling till pension, salary sacrifice to occupational pension (port of src/lib/salary/lonevaxling.ts).

For every 1 SEK of salary reduction the pension contribution is 1.058 SEK, which keeps the employer roughly
cost-neutral (the reduced salary carries less avgifter). Computed on the TS's doubles.
"""

import math
from dataclasses import dataclass

from api.money import round_ore_double


@dataclass(frozen=True, slots=True)
class LoneVaxlingPensionProvision:
  salary_reduction: float
  pension_contribution: float
  slp_on_pension: float


class InvalidSlpRateError(ValueError):
  pass


def calculate_lone_vaxling_pension_provision(reduction_amount: float, slp_rate: float) -> LoneVaxlingPensionProvision:
  if not math.isfinite(slp_rate) or slp_rate < 0 or slp_rate > 1:
    raise InvalidSlpRateError("Payroll configuration has an invalid SLP rate")
  salary_reduction = round_ore_double(abs(reduction_amount))
  pension_contribution = round_ore_double(salary_reduction * 1.058)
  slp_on_pension = round_ore_double(pension_contribution * slp_rate)
  return LoneVaxlingPensionProvision(salary_reduction=salary_reduction, pension_contribution=pension_contribution, slp_on_pension=slp_on_pension)
