"""Which assets the per-unit engine (component_depreciation) plans, and the unit a plain asset is to it
(src/lib/bokslut/assets/asset-units.ts).

The asset-level linear paths in depreciation_engine plan from the acquisition date and know nothing of write-downs. An
asset the register has more to say about goes through the unit engine instead, as a K3 component asset already does:

- K3 components (17.4);
- mark (category 'land'), never depreciated;
- a depreciation start after the acquisition date (K3 17.18);
- a posted nedskrivning or reversal (ÅRL 4:5, K3 27): what is left after it is spread over the remaining life (K3 27.15
  kommentar).

For any other asset the unit engine and the asset-level path give the same charge.
"""

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

from api.closing.asset_write_downs import effective_adjustments
from api.closing.component_depreciation import DepreciationUnit, has_components, plan_anchor, plan_opening
from api.money import round_ore


def is_land(asset: Mapping[str, Any]) -> bool:
  return asset["category"] == "land"


def depreciation_start_of(asset: Mapping[str, Any]) -> str:
  """The day depreciation starts: the start date (K3 17.18), else the acquisition date."""
  return max(asset.get("depreciation_start_date") or "", asset["acquisition_date"])


def uses_unit_engine(asset: Mapping[str, Any]) -> bool:
  return has_components(asset) or is_land(asset) or depreciation_start_of(asset) != asset["acquisition_date"] or bool(effective_adjustments(asset))


def plain_asset_unit(
  asset: Mapping[str, Any], period_start: str, *, posted: Decimal, written_down: Decimal, is_complete: Callable[[str], bool]
) -> DepreciationUnit:
  """A plain (non-component) asset as one depreciation unit: `posted` and `written_down` are what is on the books for it
  before the period, `is_complete` history_complete_from for the unit's anchor."""
  opening = plan_opening(asset.get("opening_accumulated_depreciation"), asset.get("opening_depreciation_date"))
  start_date = depreciation_start_of(asset)
  anchor = plan_anchor(start_date, opening)
  return DepreciationUnit(
    key=asset["id"],
    name=asset["name"],
    cost=round_ore(asset["acquisition_cost"]),
    salvage=round_ore(asset.get("salvage_value") or 0),
    useful_life_months=None if is_land(asset) or not asset["useful_life_months"] > 0 else asset["useful_life_months"],
    start_date=start_date,
    opening=opening,
    posted_before=round_ore(posted),
    written_down_before=round_ore(written_down),
    revalued_before=Decimal(0),
    end_date=asset.get("disposed_at"),
    history_complete=anchor >= period_start or is_complete(anchor),
  )
