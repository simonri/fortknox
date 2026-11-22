"""Löneväxling till pension, salary sacrifice to occupational pension (port of src/lib/salary/lonevaxling.ts; the
pension provision was ported early by salary.api.01, the advisory calculator by salary.api.04).

For every 1 SEK of salary reduction the pension contribution is 1.058 SEK, which keeps the employer roughly
cost-neutral (the reduced salary carries less avgifter). The calculator warns when the reduced salary falls below the
PGI/SGI floor (8.07 × IBB / 12) and when the annual contribution exceeds 10 × PBB. Computed on the TS's doubles.
"""

import math
from dataclasses import dataclass, field
from typing import Any

from api.common.js_json import js_number
from api.money import js_math_round, round_ore_double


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


@dataclass(frozen=True, slots=True)
class LoneVaxlingStep:
  label: str
  formula: str
  input: dict[str, float | str]
  output: float


@dataclass(frozen=True, slots=True)
class LoneVaxlingResult:
  salary_reduction: float
  pension_contribution: float
  pre_reduction_salary: float
  post_reduction_salary: float
  saved_avgifter: float
  slp_on_pension: float
  net_employer_saving: float
  warnings: list[str] = field(default_factory=list)
  steps: list[LoneVaxlingStep] = field(default_factory=list)


def _r(x: float) -> float:
  return js_math_round(x * 100) / 100


def calculate_lone_vaxling(reduction_amount: float, current_monthly_salary: float, config: dict[str, Any], avgifter_rate: float = 0.3142) -> LoneVaxlingResult:
  """The löneväxling impact of a monthly bruttolöneavdrag, for an employee's avgifter rate. `config` is the year's
  PayrollConfig (load_payroll_config's camelCase keys)."""
  steps: list[LoneVaxlingStep] = []
  warnings: list[str] = []

  factor = 1.058
  provision = calculate_lone_vaxling_pension_provision(reduction_amount, config["slpRate"])
  pension_contribution, slp_on_pension = provision.pension_contribution, provision.slp_on_pension
  steps.append(LoneVaxlingStep("Pensionsavsättning", "reduction × 1.058", {"reduction": reduction_amount, "factor": factor}, pension_contribution))

  post_reduction_salary = _r(current_monthly_salary - reduction_amount)
  steps.append(
    LoneVaxlingStep("Ny bruttolön", "current - reduction", {"current": current_monthly_salary, "reduction": reduction_amount}, post_reduction_salary)
  )

  saved_avgifter = _r(reduction_amount * avgifter_rate)
  steps.append(
    LoneVaxlingStep("Sparade arbetsgivaravgifter", "reduction × avgifter_rate", {"reduction": reduction_amount, "avgifter_rate": avgifter_rate}, saved_avgifter)
  )

  steps.append(
    LoneVaxlingStep("Särskild löneskatt på pension", "pension × SLP_rate", {"pension": pension_contribution, "slp_rate": config["slpRate"]}, slp_on_pension)
  )

  net_employer_saving = _r(saved_avgifter - pension_contribution - slp_on_pension + reduction_amount)
  steps.append(
    LoneVaxlingStep(
      "Nettoresultat arbetsgivare",
      "saved_avgifter - pension - slp + reduction",
      {"saved_avgifter": saved_avgifter, "pension": pension_contribution, "slp": slp_on_pension, "reduction": reduction_amount},
      net_employer_saving,
    )
  )

  pgi_floor = _r(8.07 * config["inkomstbasbelopp"] / 12)
  if post_reduction_salary < pgi_floor:
    warnings.append(
      f"Varning: Ny lön {js_number(_r(post_reduction_salary))} SEK < PGI-golv {js_number(_r(pgi_floor))} SEK/mån. "
      + "Reducerad allmän pension och sjukpenninggrundande inkomst (SGI)."
    )

  annual_pension_cap = _r(10 * config["prisbasbelopp"])
  annual_contribution = _r(pension_contribution * 12)
  if annual_contribution > annual_pension_cap:
    warnings.append(
      f"Varning: Årsvis pensionsavsättning {js_number(_r(annual_contribution))} SEK överstiger taket {js_number(_r(annual_pension_cap))} SEK (10 × PBB)."
    )

  return LoneVaxlingResult(
    salary_reduction=reduction_amount,
    pension_contribution=pension_contribution,
    pre_reduction_salary=current_monthly_salary,
    post_reduction_salary=post_reduction_salary,
    saved_avgifter=saved_avgifter,
    slp_on_pension=slp_on_pension,
    net_employer_saving=net_employer_saving,
    warnings=warnings,
    steps=steps,
  )
