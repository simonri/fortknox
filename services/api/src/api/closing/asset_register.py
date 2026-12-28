"""The asset register's own rules (the pure part of src/lib/bokslut/assets/asset-service.ts): the BAS accounts of each
category, what a land row may hold, when a row has reached the books, and the plan of a component patch. The reads and
writes are api.closing.service's.

An asset is its row as api.closing.repository reads it: ids and dates as text, amounts as Decimal.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from api.closing.asset_k3_components import allocate_opening_to_components, amount_of, components_opening_total, components_state_opening, validate_components
from api.closing.asset_opening_depreciation import AssetOpeningDepreciationInvalidError
from api.closing.component_depreciation import ComponentPlan, active_components_of
from api.money import round_ore

type AssetReachedBooks = Literal["disposed", "depreciation_posted"]

# Every account here must exist in the BAS reference, so the engine's backfill can seed it on a minimal chart: otherwise
# depreciation refuses it as missing.
DEFAULT_ACCOUNTS_BY_CATEGORY: dict[str, dict[str, str]] = {
  # A purchased intangible (licence, patent, trademark) under either framework: 1010/1019 carry the company's OWN
  # development only, which is opted into (OWN_DEVELOPMENT_ACCOUNTS).
  "immaterial": {"asset": "1090", "accumulated": "1099", "expense": "7810"},
  "building": {"asset": "1110", "accumulated": "1119", "expense": "7821"},
  # Mark is never depreciated (K2 10.29 kommentar, K3 17.4): the accumulated account only ever carries a write-down
  # (ÅRL 4:5). BAS 2026 has no 12x8 of its own for mark; 1118 sits in the same balance-sheet post. 7820 is never booked.
  "land": {"asset": "1130", "accumulated": "1118", "expense": "7820"},
  "land_improvement": {"asset": "1150", "accumulated": "1159", "expense": "7824"},
  "machinery": {"asset": "1210", "accumulated": "1219", "expense": "7831"},
  "equipment": {"asset": "1220", "accumulated": "1229", "expense": "7832"},
  # BAS 2026 splits kontogrupp 12 by production use, not by kind: a car or a computer used FOR production is machinery
  # (1216 / 1214 on 1219). Not for production is the right default for a small company.
  "vehicle": {"asset": "1226", "accumulated": "1229", "expense": "7832"},
  "computer": {"asset": "1224", "accumulated": "1229", "expense": "7832"},
  "other_tangible": {"asset": "1290", "accumulated": "1299", "expense": "7839"},
}

# The company's own development expenditure capitalised under K3 (18.12, the aktiveringsmodell of 18.7). Excluded under
# K2 (BFNAR 2016:10 punkt 10.4), and under K3 only for a company that has chosen the aktiveringsmodell.
OWN_DEVELOPMENT_ACCOUNTS: dict[str, str] = {"asset": "1010", "accumulated": "1019", "expense": "7810"}

# The legitimate account span per category, [from, to] inclusive. Vehicles and computers share the wide inventarier span
# on purpose: BAS 2026 has no narrow per-kind window, and assets booked on the pre-2026 accounts (1240/1249, 1250/1259)
# must stay editable.
BAS_RANGES_BY_CATEGORY: dict[str, dict[str, tuple[str, str]]] = {
  "immaterial": {"asset": ("1010", "1099"), "accumulated": ("1010", "1099"), "expense": ("7810", "7819")},
  "building": {"asset": ("1100", "1199"), "accumulated": ("1100", "1199"), "expense": ("7820", "7829")},
  "land": {"asset": ("1130", "1149"), "accumulated": ("1100", "1199"), "expense": ("7820", "7829")},
  "land_improvement": {"asset": ("1150", "1159"), "accumulated": ("1150", "1159"), "expense": ("7820", "7829")},
  "machinery": {"asset": ("1210", "1219"), "accumulated": ("1210", "1219"), "expense": ("7830", "7839")},
  "equipment": {"asset": ("1220", "1229"), "accumulated": ("1220", "1229"), "expense": ("7830", "7839")},
  "vehicle": {"asset": ("1210", "1269"), "accumulated": ("1210", "1269"), "expense": ("7830", "7839")},
  "computer": {"asset": ("1210", "1269"), "accumulated": ("1210", "1269"), "expense": ("7830", "7839")},
  "other_tangible": {"asset": ("1280", "1299"), "accumulated": ("1280", "1299"), "expense": ("7830", "7839")},
}


class AssetNotFoundError(Exception):
  code = "ASSET_NOT_FOUND"


class AssetOwnDevelopmentRefusedError(Exception):
  """Why own development expenditure cannot be capitalised: k2 (BFNAR 2016:10 punkt 10.4 forbids it) or model (K3 18.7:
  the company has not chosen the aktiveringsmodell)."""

  code = "OWN_DEVELOPMENT_NOT_CAPITALISED"
  name = "AssetOwnDevelopmentRefusedError"

  def __init__(self, reason: Literal["k2", "model"]) -> None:
    super().__init__(
      "Eget utvecklingsarbete får inte tas upp som tillgång enligt K2 (BFNAR 2016:10 punkt 10.4)."
      if reason == "k2"
      else "Välj aktiveringsmodellen för internt upparbetade immateriella tillgångar (K3 punkt 18.7) under Inställningar, "
      + "Bokföring, innan eget utvecklingsarbete tas upp som tillgång."
    )
    self.reason = reason


class AssetLandInvalidError(Exception):
  """A land asset (mark) given something only a depreciated asset has: a useful life, a salvage value, an opening, a
  start date or components (400)."""

  code = "INVALID_LAND_ASSET"
  name = "AssetLandInvalidError"

  def __init__(self) -> None:
    super().__init__("INVALID_LAND_ASSET")


class AssetOwnDevelopmentAccountError(Exception):
  code = "OWN_DEVELOPMENT_ACCOUNT"
  name = "AssetOwnDevelopmentAccountError"

  def __init__(self) -> None:
    super().__init__(
      "Bara en tillgång på konto 1010-1019 (balanserade utgifter för utvecklingsarbeten) kan markeras som eget "
      + "utvecklingsarbete. Flytta den till konto 1010 först om det är eget utvecklingsarbete."
    )


class AssetCorrectionBlockedError(Exception):
  """A change of the depreciation basis once it has driven a voucher: allowing it would silently desync the posted
  vouchers from the register, so the caller must storno first (409)."""

  code = "ASSET_CORRECTION_BLOCKED"
  name = "AssetCorrectionBlockedError"

  def __init__(self, reason: AssetReachedBooks) -> None:
    super().__init__(
      "Cannot correct acquisition date/cost/category of a disposed asset: reverse the disposal first."
      if reason == "disposed"
      else "Cannot correct acquisition date/cost/category after depreciation has been posted: reverse the depreciation (storno) first."
    )
    self.reason = reason


class AssetDeleteBlockedError(Exception):
  code = "ASSET_DELETE_BLOCKED"
  name = "AssetDeleteBlockedError"

  def __init__(self, reason: AssetReachedBooks) -> None:
    super().__init__(
      "Cannot delete a disposed asset: the disposal voucher references it. Reverse the disposal with storno first."
      if reason == "disposed"
      else "Cannot delete an asset with posted depreciation: reverse the depreciation (storno) first, or dispose the asset."
    )
    self.reason = reason


class AssetComponentsInvalidError(Exception):
  """A component breakdown that fails validation (400)."""

  code = "INVALID_K3_COMPONENTS"
  name = "AssetComponentsInvalidError"

  def __init__(self, errors: list[str]) -> None:
    super().__init__(" ".join(errors))
    self.errors = errors


def default_accounts_for_category(category: str, framework: str | None, *, internally_generated: bool = False) -> dict[str, str]:
  """{asset, accumulated, expense}: the category default, or the own-development pair when the caller registers
  internally generated development expenditure under K3."""
  if category == "immaterial" and internally_generated and framework == "k3":
    return dict(OWN_DEVELOPMENT_ACCOUNTS)
  return dict(DEFAULT_ACCOUNTS_BY_CATEGORY[category])


def is_own_development_account(account: str | None) -> bool:
  """BAS kontogrupp 101: balanserade utgifter för the company's own development."""
  return account is not None and re.fullmatch(r"101[0-9]", account) is not None


def in_bas_range(account: str, range_: tuple[str, str]) -> bool:
  return range_[0] <= account <= range_[1]


def land_row_valid(row: Mapping[str, Any]) -> bool:
  """Whether the asset as it will be stored is a lawful land row: no salvage value, opening, start date or components on
  category 'land'; True for every other category."""
  if row["category"] != "land":
    return True
  return (
    amount_of(row.get("salvage_value")) == 0
    and amount_of(row.get("opening_accumulated_depreciation")) == 0
    and not row.get("depreciation_start_date")
    and not row.get("k3_components")
  )


def asset_delete_block_reason(asset: Mapping[str, Any], has_posted_depreciation_rows: bool) -> AssetReachedBooks | None:
  """The single definition of "reached the books", so every door derives `deletable` from the same rule."""
  if asset.get("disposed_at") or asset.get("disposal_journal_entry_id"):
    return "disposed"
  if has_posted_depreciation_rows:
    return "depreciation_posted"
  # A component replacement (K3 17.21A) posted a voucher too, and so did a nedskrivning (reversed or not: its voucher
  # stays in the books).
  if any(component.get("derecognition_journal_entry_id") for component in asset.get("components") or []):
    return "depreciation_posted"
  return "depreciation_posted" if asset.get("value_adjustments") else None


def resolve_component_openings(components: list[dict[str, Any]], amount: Any, stated_per: str | None, asset_acquisition_date: str) -> list[dict[str, Any]]:
  """The components with their openings settled: as stated per component, or an amount stated for the whole asset split
  over them. Stating both is accepted only when they agree."""
  asset_amount = round_ore(amount_of(amount))
  if components_state_opening(components):
    if asset_amount > 0 and abs(components_opening_total(components) - asset_amount) > Decimal("0.005"):
      raise AssetOpeningDepreciationInvalidError(
        [
          {
            "kind": "exceeds_cost",
            "path": "opening_accumulated_depreciation",
            "message": "Redan avskrivet belopp för tillgången stämmer inte med summan av komponenternas redan avskrivna belopp.",
          }
        ]
      )
    return components
  if asset_amount <= 0 or not stated_per:
    return components
  return allocate_opening_to_components(components, asset_amount, stated_per, asset_acquisition_date)


def opening_columns(amount: Any, stated_per: str | None) -> dict[str, Any]:
  """The opening pair as it is stored: the amount to the öre, and no date without an amount."""
  rounded = round_ore(amount_of(amount))
  return {"opening_accumulated_depreciation": rounded, "opening_depreciation_date": stated_per if rounded > 0 else None}


def component_columns(component: Mapping[str, Any], asset_acquisition_date: str, sort_order: int) -> dict[str, Any]:
  """The asset_components columns of a component input: amounts to the öre, and no opening date without an amount."""
  own_date = component.get("acquisition_date")
  return {
    "name": component["name"].strip(),
    "cost": round_ore(component["cost"]),
    "useful_life_months": component["useful_life_months"],
    "salvage_value": round_ore(amount_of(component.get("salvage_value"))),
    "acquisition_date": own_date if own_date is not None else asset_acquisition_date,
    "depreciation_start_date": component.get("depreciation_start_date"),
    **opening_columns(component.get("opening_accumulated_depreciation"), component.get("opening_depreciation_date")),
    "sort_order": sort_order,
  }


@dataclass(frozen=True)
class ComponentRowUpdate:
  id: str
  changes: dict[str, Any]


@dataclass(frozen=True)
class ComponentInsert:
  component: dict[str, Any]
  sort_order: int


@dataclass(frozen=True)
class ComponentPatchPlan:
  # The rest of the patch, for the asset row.
  remaining: dict[str, Any]
  # True when the asset has components after the patch.
  component_asset: bool
  # The asset's acquisition date after the patch: a new component's default.
  final_date: str
  deletes: list[str] = field(default_factory=list)
  updates: list[ComponentRowUpdate] = field(default_factory=list)
  inserts: list[ComponentInsert] = field(default_factory=list)


def _own_start_date(stored: ComponentPlan) -> str | None:
  return None if stored.depreciation_start_date == stored.acquisition_date else stored.depreciation_start_date


def stored_component_columns(stored: ComponentPlan) -> dict[str, Any]:
  return {
    "name": stored.name,
    "cost": stored.cost,
    "useful_life_months": stored.useful_life_months,
    "salvage_value": stored.salvage,
    "acquisition_date": stored.acquisition_date,
    "depreciation_start_date": _own_start_date(stored),
    "opening_accumulated_depreciation": stored.opening.amount if stored.opening else Decimal(0),
    "opening_depreciation_date": stored.opening.date if stored.opening else None,
    "sort_order": stored.sort_order,
  }


def plan_component_patch(existing: Mapping[str, Any], body: Mapping[str, Any]) -> ComponentPatchPlan:
  """Plan a patch of a component asset, or of an asset getting or losing its components, without writing anything.
  `body` is UpdateAssetSchema's parse output: only the keys the caller sent.

  - `k3_components` is the full list after the patch: an element with a `component_id` updates that component (only the
    fields that changed are written, so a renamed or re-estimated component keeps its posted basis), one without
    registers a new component (K3 17.5), an active component left out is removed (refused by the database once it has
    reached the books), None removes them all;
  - the asset's cost follows its components; a cost given with them must equal their sum, and an asset getting
    components keeps the cost it has on the books unless the patch changes it;
  - an opening given for the whole asset is split over components that state none (allocate_opening_to_components);
  - the asset-level cost, salvage value and opening are left out of the row update for a component asset: the database
    writes their sums."""
  current = active_components_of(existing)
  stored_by_id = {component.id: component for component in current}
  lists_components = "k3_components" in body
  touches_opening = "opening_accumulated_depreciation" in body or "opening_depreciation_date" in body
  final_date = body["acquisition_date"] if body.get("acquisition_date") is not None else existing["acquisition_date"]
  remaining = {key: value for key, value in body.items() if key != "k3_components"}

  def completed(component: Mapping[str, Any]) -> dict[str, Any]:
    """The component after the patch: a field left out of an existing one keeps its stored value, None clears it."""
    stored = stored_by_id.get(component.get("component_id") or "")
    if stored is None:
      return dict(component)
    columns = stored_component_columns(stored)
    after = dict(component)
    if after.get("salvage_value") is None:
      after["salvage_value"] = stored.salvage
    if after.get("acquisition_date") is None:
      # An original component moves with a corrected asset acquisition date.
      after["acquisition_date"] = final_date if stored.acquisition_date == existing["acquisition_date"] else stored.acquisition_date
    after.setdefault("depreciation_start_date", columns["depreciation_start_date"])
    if touches_opening and not lists_components:
      # A new opening for the whole asset is split again below.
      return {**after, "opening_accumulated_depreciation": Decimal(0), "opening_depreciation_date": None}
    if after.get("opening_accumulated_depreciation") is None:
      after["opening_accumulated_depreciation"] = columns["opening_accumulated_depreciation"]
    after.setdefault("opening_depreciation_date", columns["opening_depreciation_date"])
    return after

  listed: Sequence[Mapping[str, Any]] = (
    body["k3_components"] or []
    if lists_components
    else [{"component_id": c.id, "name": c.name, "cost": c.cost, "useful_life_months": c.useful_life_months} for c in current]
  )
  target = [completed(component) for component in listed]
  if not target:
    return ComponentPatchPlan(remaining, component_asset=False, final_date=final_date, deletes=[component.id for component in current])

  if existing.get("disposed_at"):
    raise AssetCorrectionBlockedError("disposed")

  if body.get("acquisition_cost") is not None:
    expected_cost = body["acquisition_cost"]
  elif current:
    expected_cost = round_ore(sum((amount_of(component["cost"]) for component in target), Decimal(0)))
  else:
    expected_cost = existing["acquisition_cost"]
  errors = validate_components({"acquisition_cost": expected_cost, "acquisition_date": final_date, "k3_components": target})["errors"]
  errors += [
    f"{component['name']}: komponenten finns inte bland tillgångens aktiva komponenter."
    for component in target
    if component.get("component_id") and component["component_id"] not in stored_by_id
  ]
  if body.get("salvage_value"):
    errors.append("Restvärdet anges per komponent för en tillgång med komponenter.")
  if errors:
    raise AssetComponentsInvalidError(errors)

  if touches_opening or not current:
    opening = body if touches_opening else existing
    target = resolve_component_openings(target, opening.get("opening_accumulated_depreciation"), opening.get("opening_depreciation_date"), final_date)

  for column in ("acquisition_cost", "salvage_value", "opening_accumulated_depreciation", "opening_depreciation_date"):
    remaining.pop(column, None)

  kept = {component.get("component_id") for component in target}
  updates: list[ComponentRowUpdate] = []
  inserts: list[ComponentInsert] = []
  for index, component in enumerate(target):
    stored = stored_by_id.get(component.get("component_id") or "")
    if stored is None:
      inserts.append(ComponentInsert(component, index))
      continue
    desired, held = component_columns(component, final_date, index), stored_component_columns(stored)
    changes = {column: value for column, value in desired.items() if value != held[column]}
    if changes:
      updates.append(ComponentRowUpdate(stored.id, changes))
  return ComponentPatchPlan(
    remaining,
    component_asset=True,
    final_date=final_date,
    deletes=[component.id for component in current if component.id not in kept],
    updates=updates,
    inserts=inserts,
  )
