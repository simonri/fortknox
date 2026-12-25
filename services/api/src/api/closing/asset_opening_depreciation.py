"""An asset's opening accumulated depreciation, "Redan avskrivet per <datum>": depreciation booked in a previous system
before the asset entered Fortknox (src/lib/bokslut/assets/opening-depreciation.ts). Pure; shared by the create schema and
the update path, which has to judge the row as it will END UP.

The amount never becomes a voucher: it is already in the imported ledger's 12x9 balance. It only tells the depreciation
engine how much of the acquisition cost is already written off.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.closing.asset_k3_components import amount_of
from api.common.dates import today_iso_stockholm
from api.money import round_ore

_AMOUNT = "opening_accumulated_depreciation"
_DATE = "opening_depreciation_date"


class AssetOpeningDepreciationInvalidError(Exception):
  """The row as it would end up fails validate_opening_depreciation, whose issues these are (400)."""

  code = "INVALID_OPENING_DEPRECIATION"
  name = "AssetOpeningDepreciationInvalidError"

  def __init__(self, issues: list[dict[str, str]]) -> None:
    super().__init__(" ".join(issue["message"] for issue in issues))
    self.issues = issues


def validate_opening_depreciation(value: Mapping[str, Any], today: str | None = None) -> list[dict[str, str]]:
  """[{kind, path, message}] for the candidate {acquisition_cost, acquisition_date, salvage_value?,
  opening_accumulated_depreciation?, opening_depreciation_date?, k3_components?}. `kind` is a stable key: the dialogs map
  it to a message in the active locale.

  - 0 <= amount <= acquisition cost - salvage value (the CHECK enforces the same): planenlig avskrivning never writes
    off the restvärde, so an opening above the depreciable base would leave a negative plan.
  - An amount above 0 needs the date it is stated per, not after today and not before the acquisition date.
  - With K3 components the amount is the components' total: their depreciable bases cap it, and the asset service splits
    it over them unless each component states its own (K3 17.4)."""
  today = today if today is not None else today_iso_stockholm()
  issues: list[dict[str, str]] = []
  amount = amount_of(value.get(_AMOUNT))
  stated_per = value.get(_DATE)

  if not amount.is_finite() or amount < 0:
    return [{"kind": "negative", "path": _AMOUNT, "message": "Redan avskrivet belopp får inte vara negativt."}]
  components = value.get("k3_components")
  if isinstance(components, list) and components:
    depreciable_base = round_ore(
      sum(
        (amount_of(c["cost"]) - amount_of(c.get("salvage_value")) for c in components if c.get("useful_life_months", 0) is not None),
        Decimal(0),
      )
    )
  else:
    depreciable_base = round_ore(amount_of(value["acquisition_cost"]) - amount_of(value.get("salvage_value")))
  if amount > depreciable_base:
    issues.append({"kind": "exceeds_cost", "path": _AMOUNT, "message": "Redan avskrivet belopp får inte överstiga anskaffningsvärdet minus restvärdet."})
  if amount > 0 and not stated_per:
    issues.append({"kind": "date_required", "path": _DATE, "message": "Ange datumet som redan avskrivet belopp avser."})
  if amount > 0 and stated_per:
    if stated_per > today:
      issues.append({"kind": "date_future", "path": _DATE, "message": "Datumet för redan avskrivet belopp får inte vara senare än i dag."})
    if stated_per < value["acquisition_date"]:
      issues.append({"kind": "date_before_acquisition", "path": _DATE, "message": "Datumet för redan avskrivet belopp får inte vara före anskaffningsdatumet."})
  return issues
