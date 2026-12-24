"""Benefit (förmån) valuation, Skatteverket's förmånsbeskattning rules (port of src/lib/salary/benefits.ts): the
cykelförmån. The bilförmån, kostförmån and friskvård calculators left with upstream (salary.delta.05).

Amounts are the doubles the TS computed, rounded to öre with `Math.round(x * 100) / 100` where the TS did.
"""

from typing import Any

from api.money import js_round2, to_double

# Skatteverket: up to 3 000 kr per year of a bike benefit is tax-free; the excess is taxable.
BIKE_BENEFIT_TAX_FREE_ALLOWANCE = 3000


def _num(value: Any) -> float | int:
  """A JS number result as JSON writes it: integral values as ints."""
  as_float = float(value)
  return int(as_float) if as_float.is_integer() else as_float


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
