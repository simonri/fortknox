"""Adjustment of input VAT on investment goods (jämkning) under Mervärdesskattelagen (2023:200), chapter 15
(src/lib/bokslut/assets/jamkning.ts).

The acquisition year and the disposal year both count in the adjustment period. The basis is the total original input
VAT, not only the amount that was deducted at acquisition. The share is computed in the TS's doubles before it is
rounded to the öre."""

import re
from decimal import Decimal
from typing import Any

from api.bookkeeping.gross_split import net_vat
from api.money import from_double, round_ore, to_double

_REAL_PROPERTY_ACCOUNT = re.compile(r"11[0-9]{2}")
_REAL_PROPERTY_CATEGORIES = ("building", "land", "land_improvement")
_ISO_DAY = re.compile(r"([0-9]{4})-[0-9]{2}-[0-9]{2}")


def assess_jamkning(
  *,
  acquisition_date: str,
  disposal_date: str,
  original_input_vat: Decimal | float,
  original_deduction_percent: Decimal | float,
  disposal_type: str,
  category: str | None = None,
  bas_asset_account: str | None = None,
  vat_treatment: str | None = None,
  net_proceeds: Decimal | float = 0,
) -> dict[str, Any]:
  """Assess a disposal with the one-time adjustment formula of ML 15:13-18. A taxable sale of movable property is capped
  at 25 percent of the net proceeds."""
  real_property = _is_real_property(bas_asset_account, category)
  total_years, threshold = _period_of(real_property)
  remaining_years = _years_remaining(acquisition_date, disposal_date, total_years)
  original_percent = min(100, max(0, original_deduction_percent))
  base: dict[str, Any] = {
    "is_investment_good": original_input_vat >= threshold,
    "threshold": threshold,
    "total_years": total_years,
    "remaining_years": remaining_years,
    "original_deduction_percent": original_percent,
  }

  def none(reason: str, new_percent: Decimal | float) -> dict[str, Any]:
    return {**base, "new_deduction_percent": new_percent, "direction": "none", "amount": Decimal(0), "capped": False, "reason": reason}

  if not base["is_investment_good"]:
    return none("below_threshold", original_percent)
  if remaining_years == 0:
    return none("outside_adjustment_period", original_percent)
  if disposal_type == "scrap":
    return none("scrap", original_percent)
  if disposal_type == "business_transfer":
    return {**none("transferred", original_percent), "new_deduction_percent": None, "direction": "transferred"}

  retains_deduction = vat_treatment is not None and vat_treatment != "exempt"
  new_percent = 100 if retains_deduction else 0
  change = new_percent - to_double(original_percent)
  if abs(change) < 5:
    return none("change_below_five_points", new_percent)

  amount = round_ore(to_double(original_input_vat) * (abs(change) / 100) * (remaining_years / total_years))
  capped = False
  if not real_property and change > 0 and retains_deduction:
    cap = from_double(net_vat(max(0.0, to_double(net_proceeds)), 0.25))
    if amount > cap:
      amount, capped = cap, True
  return {
    **base,
    "new_deduction_percent": new_percent,
    "direction": "increase" if change > 0 else "decrease",
    "amount": amount,
    "capped": capped,
    "reason": "adjustment",
  }


def assess_jamkning_eligibility(
  *, acquisition_date: str, disposal_date: str, category: str | None = None, bas_asset_account: str | None = None
) -> dict[str, Any]:
  total_years, threshold = _period_of(_is_real_property(bas_asset_account, category))
  remaining_years = _years_remaining(acquisition_date, disposal_date, total_years)
  return {
    "total_years": total_years,
    "elapsed_years": max(0, _iso_year(disposal_date) - _iso_year(acquisition_date)),
    "remaining_years": remaining_years,
    "within_adjustment_period": remaining_years > 0,
    "threshold": threshold,
  }


def _period_of(real_property: bool) -> tuple[int, int]:
  """(years in the adjustment period, original input VAT that makes an investment good)."""
  return (10, 100_000) if real_property else (5, 50_000)


def _is_real_property(bas_asset_account: str | None, category: str | None) -> bool:
  if bas_asset_account and _REAL_PROPERTY_ACCOUNT.fullmatch(bas_asset_account):
    return True
  return category in _REAL_PROPERTY_CATEGORIES


def _years_remaining(acquisition_date: str, disposal_date: str, total_years: int) -> int:
  return max(0, min(total_years, total_years - (_iso_year(disposal_date) - _iso_year(acquisition_date))))


def _iso_year(value: str) -> int:
  match = _ISO_DAY.fullmatch(value)
  return int(match[1]) if match else 0
