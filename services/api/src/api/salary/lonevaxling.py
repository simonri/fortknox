"""Löneväxling pension provision (port of the calculateLoneVaxlingPensionProvision part of
src/lib/salary/lonevaxling.ts, ported early by salary.api.01; calculateLoneVaxling, the advisory calculator, stays
with salary.api.04): pension = reduction × 1.058, SLP on the pension at the run's snapshotted rate."""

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
