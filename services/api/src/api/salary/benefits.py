"""Benefit (förmån) valuation, Skatteverket's förmånsbeskattning rules (port of src/lib/salary/benefits.ts;
calculateBikeBenefit ported early by salary.api.01, the rest by salary.api.02).

Amounts are the doubles the TS computed (a config value or a parsed body carries them as Decimal), rounded to öre with
`Math.round(x * 100) / 100` where the TS did.
"""

from typing import Any, Literal

from api.common.js_json import js_number
from api.money import js_round2, to_double

# Skatteverket: up to 3 000 kr per year of a bike benefit is tax-free; the excess is taxable.
BIKE_BENEFIT_TAX_FREE_ALLOWANCE = 3000


def _num(value: Any) -> float | int:
  """A JS number result as JSON writes it: integral values as ints."""
  as_float = float(value)
  return int(as_float) if as_float.is_integer() else as_float


def _r(value: float) -> float:
  return float(js_round2(value))


# Miljöbil reductions of the nybilspris (each capped at half the price).
_ENVIRONMENTAL_REDUCTIONS = {"electric": 350000, "plugin_hybrid": 140000, "gas": 100000}


def calculate_car_benefit(params: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
  """Monthly bilförmån (Gen3, from July 2021): 0.29 x PBB + pris x (0.70 x SLR + 0.01) + 0.13 x pris + fordonsskatt per
  year, the miljöbil reduction on the price first (max 50 %), 25 % off for high mileage, then / 12."""
  steps: list[dict[str, Any]] = []
  nybilspris = to_double(params["nybilspris"])
  adjusted_price = nybilspris

  environmental_type = params.get("environmentalType")
  if params.get("isEnvironmental") and environmental_type:
    max_reduction = min(_ENVIRONMENTAL_REDUCTIONS.get(environmental_type) or 0, nybilspris * 0.5)
    adjusted_price = nybilspris - max_reduction
    steps.append(
      {
        "label": f"Miljöbilsreduktion ({environmental_type})",
        "formula": "nybilspris - reduction (max 50%)",
        "input": {"nybilspris": _num(nybilspris), "reduction": _num(max_reduction)},
        "output": _num(adjusted_price),
      }
    )

  pbb = to_double(config["prisbasbelopp"])
  slr = to_double(config["bilformanSlr"])
  fordonsskatt = to_double(params["fordonsskatt"])
  pbb_component = _r(0.29 * pbb)
  rate_component = _r(adjusted_price * (0.70 * slr + 0.01))
  percent_component = _r(0.13 * adjusted_price)
  annual_value = _r(pbb_component + rate_component + percent_component + fordonsskatt)
  steps.append(
    {
      "label": "Bilförmån (Gen3)",
      "formula": "0.29×PBB + pris×(0.70×SLR+0.01) + 0.13×pris + fordonsskatt",
      "input": {"pbb": _num(pbb), "slr": _num(slr), "adjusted_price": _num(adjusted_price), "fordonsskatt": _num(fordonsskatt)},
      "output": _num(annual_value),
    }
  )

  final_annual = annual_value
  if params.get("highMileage"):
    final_annual = _r(annual_value * 0.75)
    steps.append({"label": "Milreduktion (≥30 000 km/år)", "formula": "annual × 75%", "input": {"annual": _num(annual_value)}, "output": _num(final_annual)})

  monthly_value = _r(final_annual / 12)
  steps.append({"label": "Månatligt förmånsvärde", "formula": "annual / 12", "input": {"annual": _num(final_annual)}, "output": _num(monthly_value)})
  return {"monthlyValue": _num(monthly_value), "annualValue": _num(final_annual), "steps": steps}


type MealType = Literal["full_day", "lunch", "breakfast"]


def get_meal_benefit_value(meal_type: MealType, config: dict[str, Any]) -> Any:
  """The kostförmån schablonvärde of the meal; None (the TS's undefined) for an unknown type."""
  key = {"full_day": "kostformanHeldag", "lunch": "kostformanLunch", "breakfast": "kostformanFrukost"}.get(meal_type)
  return config[key] if key else None


def calculate_wellness_benefit(amount: Any, ytd_wellness: Any, config: dict[str, Any]) -> dict[str, Any]:
  """Friskvårdsbidrag: tax-free up to the yearly cap; past it the ENTIRE year-to-date amount is taxable, not only the
  excess."""
  cap = to_double(config["friskvardCap"])
  total_ytd = to_double(ytd_wellness) + to_double(amount)
  taxable = total_ytd > cap
  formula = (
    f"YTD {js_number(total_ytd)} > {js_number(cap)}: hela beloppet skattepliktigt" if taxable else f"YTD {js_number(total_ytd)} ≤ {js_number(cap)}: skattefritt"
  )
  return {
    "taxable": taxable,
    "taxableAmount": _num(total_ytd) if taxable else 0,
    "steps": [
      {
        "label": "Friskvårdsbidrag",
        "formula": formula,
        "input": {"amount": _num(to_double(amount)), "ytd": _num(to_double(ytd_wellness)), "cap": _num(cap)},
        "output": _num(total_ytd) if taxable else 0,
      }
    ],
  }


def calculate_bike_benefit(annual_market_value: Any) -> dict[str, Any]:
  """Cykelförmån (schablon): max(0, annual market value - 3 000 kr) / 12, both steps rounded to öre, computed on the
  double the TS held (a parsed body carries the value as a Decimal)."""
  annual = max(0, to_double(annual_market_value))
  tax_free_portion = min(annual, BIKE_BENEFIT_TAX_FREE_ALLOWANCE)
  annual_taxable = _num(js_round2(annual - tax_free_portion))
  monthly_value = _num(js_round2(annual_taxable / 12))
  return {
    "monthlyValue": monthly_value,
    "annualTaxable": annual_taxable,
    "taxFreePortion": _num(tax_free_portion),
    "steps": [
      {
        "label": "Cykelförmån (schablon)",
        "formula": "max(0, årligt marknadsvärde − 3 000 kr skattefritt) / 12",
        "input": {"annual_market_value": _num(annual), "tax_free_allowance": BIKE_BENEFIT_TAX_FREE_ALLOWANCE, "annual_taxable": annual_taxable},
        "output": monthly_value,
      }
    ],
  }
