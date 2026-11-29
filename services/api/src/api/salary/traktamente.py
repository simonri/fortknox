"""Traktamente (per diem) and milersättning (mileage) (port of src/lib/salary/traktamente.ts): Skatteverket's
schablonbelopp from the year's PayrollConfig and the tremånadersregeln.

Computed on the TS's doubles; `_r` is its Math.round(x * 100) / 100. The config is the camelCase PayrollConfig of
api.salary.payroll_config. Results keep the TS keys (taxFree, taxable, totalPaid, steps); the step texts print numbers
as JS does. Pinned by tests/parity/salary (traktamente_*, mileage_allowance_*).
"""

import math
from typing import Any, Literal

from api.common.js_json import js_number
from api.money import js_math_round, to_double

type TripType = Literal["full_day", "half_day", "night"]
type MealsProvided = Literal["none", "breakfast", "lunch", "dinner", "lunch_dinner", "all"]
type VehicleType = Literal["own_car", "company_car_fossil", "company_car_electric"]

_BASE_RATE_KEY = {"full_day": "traktamenteHeldag", "half_day": "traktamenteHalvdag", "night": "traktamenteNatt"}
_TAX_FREE_RATE_KEY = {
  "own_car": "milersattningEgenBil",
  "company_car_fossil": "milersattningFormansbilFossil",
  "company_car_electric": "milersattningFormansbilEl",
}
# Meal reductions on a full day, as a share of the base rate: breakfast 15 %, lunch or dinner 35 %, both 70 %, all 85 %.
_MEAL_REDUCTION_SHARE = {"breakfast": 0.15, "lunch": 0.35, "dinner": 0.35, "lunch_dinner": 0.70, "all": 0.85}


def _r(x: float) -> float:
  return js_math_round(x * 100) / 100


def _max0(x: float) -> float:
  """Math.max(x, 0): +0 for -0, NaN kept."""
  return x if x > 0 or math.isnan(x) else 0.0


def _n(value: Any) -> str:
  return js_number(value) if isinstance(value, int | float) and not isinstance(value, bool) else str(value)


def calculate_traktamente(
  *, trip_type: TripType, days: float, meals_provided: MealsProvided, consecutive_months: float, config: dict[str, Any]
) -> dict[str, Any]:
  """Tax-free and taxable traktamente for a domestic trip. After 3 consecutive months at one location the tax-free
  maximum is 70 %, after 24 months 50 %; the employer is taken to pay the full rate."""
  steps: list[dict[str, Any]] = []
  base_rate = to_double(config[_BASE_RATE_KEY[trip_type]])

  reduction_factor = 1.0
  if consecutive_months >= 24:
    reduction_factor = 0.50
  elif consecutive_months >= 3:
    reduction_factor = 0.70

  max_tax_free_per_day = _r(base_rate * reduction_factor)

  if reduction_factor < 1.0:
    steps.append(
      {
        "label": f"Tremånadersregeln ({_n(consecutive_months)} mån)",
        "formula": f"base × {_n(reduction_factor * 100)}%",
        "input": {"base_rate": base_rate, "months": consecutive_months},
        "output": max_tax_free_per_day,
      }
    )

  meal_reduction = 0.0
  if trip_type == "full_day" and meals_provided in _MEAL_REDUCTION_SHARE:
    meal_reduction = _r(base_rate * _MEAL_REDUCTION_SHARE[meals_provided])

  tax_free_per_day = _r(_max0(max_tax_free_per_day - meal_reduction))
  tax_free = _r(tax_free_per_day * days)

  steps.append(
    {
      "label": "Skattefritt traktamente",
      "formula": "(max_tax_free - meal_reduction) × days",
      "input": {"max_per_day": max_tax_free_per_day, "meal_reduction": meal_reduction, "days": days},
      "output": tax_free,
    }
  )

  total_paid = _r(base_rate * days)
  taxable = _r(_max0(total_paid - tax_free))

  if taxable > 0:
    steps.append(
      {
        "label": "Skattepliktigt traktamente",
        "formula": "total_paid - tax_free",
        "input": {"total_paid": total_paid, "tax_free": tax_free},
        "output": taxable,
      }
    )

  return {"taxFree": tax_free, "taxable": taxable, "totalPaid": total_paid, "steps": steps}


def calculate_mileage_allowance(*, mil: float, vehicle_type: VehicleType, paid_per_mil: float, config: dict[str, Any]) -> dict[str, Any]:
  """Milersättning: up to the vehicle's tax-free rate per mil is tax free, the rest taxable."""
  tax_free_rate = to_double(config[_TAX_FREE_RATE_KEY[vehicle_type]])

  tax_free = _r(min(paid_per_mil, tax_free_rate) * mil)
  total_paid = _r(paid_per_mil * mil)
  taxable = _r(_max0(total_paid - tax_free))

  return {
    "taxFree": tax_free,
    "taxable": taxable,
    "steps": [
      {
        "label": "Milersättning",
        "formula": f"{_n(mil)} mil × {_n(paid_per_mil)} SEK/mil (skattefritt max {_n(tax_free_rate)})",
        "input": {"mil": mil, "paid_per_mil": paid_per_mil, "tax_free_rate": tax_free_rate},
        "output": total_paid,
      }
    ],
  }
