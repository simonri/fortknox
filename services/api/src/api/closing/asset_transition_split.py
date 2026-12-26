"""Splitting the register's plain assets on components at the transition to K3, BFNAR 2012:1 35.18
(src/lib/bokslut/assets/transition-split-service.ts), through split_asset_at_k3_transition. The split books nothing: the
asset's cost and accumulated depreciation are only divided (asset_transition_split_rows.py). It is undone, or made again,
while nothing has been posted per component."""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Annotated, Any, Literal, NoReturn
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.assets import service as asset_rpc
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.service import K3TransitionBlockedError, k3_transition_block_from_rpc
from api.closing import repository
from api.closing.asset_register import AssetComponentsInvalidError, AssetNotFoundError
from api.closing.asset_service import get_asset, list_assets
from api.closing.asset_transition_split_rows import TransitionSplitFigures, months_used_before, transition_split_rows
from api.closing.asset_units import depreciation_start_of
from api.closing.component_depreciation import has_components
from api.common.zod import ZInt, ZMoney, ZodModel, ZString, gt, gte, lte, max_len, min_len, trim
from api.money import round_ore

_ZERO = Decimal(0)

type TransitionSplitStatus = Literal[
  # Split at the transition; can still be changed or undone.
  "split",
  # Already on components (registered as a K3 asset); nothing to do.
  "components",
  # One plan as under K2: can be split.
  "plain",
  # Depreciation posted from the transition on: storno it before splitting.
  "later_depreciation_posted",
]


class TransitionSplitComponentSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  carrying_amount: Annotated[ZMoney, gte(0), lte(1_000_000_000_000)]
  useful_life_months: Annotated[ZInt, gt(0), lte(1200)] | None
  salvage_value: Annotated[ZMoney, gte(0), lte(1_000_000_000_000)] = 0


class TransitionSplitSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  components: Annotated[list[TransitionSplitComponentSchema], max_len(20)]


def _splittable(asset: Mapping[str, Any], transition_date: str) -> bool:
  return not asset["disposed_at"] and asset["category"] not in ("immaterial", "land") and asset["acquisition_date"] < transition_date


async def list_transition_split_candidates(session: AsyncSession, company_id: UUID, transition_date: str) -> list[dict[str, Any]]:
  """The register's tangible assets from before the transition, as the 35.18 split sees them: {asset_id, name, category,
  acquisition_date, status, cost, accumulated, carrying_amount, months_used, components}. `accumulated` is the accumulated
  depreciation at the transition, `months_used` the months of use before it (the useful lives must exceed it), `components`
  the split as made."""
  assets = [asset for asset in await list_assets(session, company_id) if _splittable(asset, transition_date)]
  if not assets:
    return []
  posted, later = await _posted_plain_history(session, company_id, [UUID(asset["id"]) for asset in assets], transition_date)
  splits = await repository.asset_transition_splits(session, company_id)

  def candidate(asset: Mapping[str, Any]) -> dict[str, Any]:
    split = splits.get(asset["id"])
    status = _status(asset, split=split is not None, later_posted=asset["id"] in later)
    if split:
      accumulated, cost = split
    else:
      cost = round_ore(asset["acquisition_cost"])
      accumulated = round_ore((asset["opening_accumulated_depreciation"] or _ZERO) + posted.get(asset["id"], _ZERO)) if status != "components" else _ZERO
    return {
      "asset_id": asset["id"],
      "name": asset["name"],
      "category": asset["category"],
      "acquisition_date": asset["acquisition_date"],
      "status": status,
      "cost": cost,
      "accumulated": accumulated,
      "carrying_amount": round_ore(cost - accumulated),
      "months_used": months_used_before(depreciation_start_of(asset), transition_date),
      "components": [_component_as_split(component) for component in asset["components"] if component["derecognised_at"] is None] if split else [],
    }

  return [candidate(asset) for asset in assets]


def _status(asset: Mapping[str, Any], *, split: bool, later_posted: bool) -> TransitionSplitStatus:
  if split:
    return "split"
  if has_components(asset):
    return "components"
  return "later_depreciation_posted" if later_posted else "plain"


def _component_as_split(component: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "name": component["name"],
    "carrying_amount": round_ore(component["cost"] - (component["opening_accumulated_depreciation"] or _ZERO)),
    "useful_life_months": component["useful_life_months"],
    "salvage_value": round_ore(component["salvage_value"] or _ZERO),
  }


async def _posted_plain_history(
  session: AsyncSession, company_id: UUID, asset_ids: Sequence[UUID], transition_date: str
) -> tuple[dict[str, Decimal], set[str]]:
  """Posted planenlig avskrivning per asset, and the assets with any from the transition on."""
  total: dict[str, Decimal] = {}
  later: set[str] = set()
  for row in await repository.posted_schedules_of_assets(session, company_id, asset_ids):
    if row["period_end"] >= transition_date:
      later.add(row["asset_id"])
    total[row["asset_id"]] = round_ore(total.get(row["asset_id"], _ZERO) + row["planned_depreciation"])
  return total, later


async def split_asset_at_transition(
  session: AsyncSession, company_id: UUID, asset_id: str, request: Mapping[str, Any], *, dry_run: bool = False
) -> dict[str, Any]:
  """Split an asset on components at the transition (35.18), make the split again, or undo it (no components). `request` is
  TransitionSplitSchema's parse output. Answers the asset as it now stands; a dry run answers {asset_id, transition_date,
  components}, the components as they would be written."""
  try:
    transition_date = await repository.k3_transition_date(session, company_id)
  except SQLAlchemyError as error:
    raise RuntimeError(f"Kunde inte läsa övergången till K3: {error}") from error
  if transition_date is None:
    raise K3TransitionBlockedError("not_started")
  asset = await get_asset(session, company_id, asset_id)
  if asset is None:
    raise AssetNotFoundError()
  rows = await _planned_rows(session, company_id, asset, transition_date, request["components"]) if request["components"] else []
  if dry_run:
    return {"asset_id": asset["id"], "transition_date": transition_date, "components": rows}
  try:
    await asset_rpc.split_asset_at_k3_transition(session, company_id, asset["id"], rows)
  except RpcError as error:
    _refuse(error)
  return await get_asset(session, company_id, asset_id) or asset


async def _planned_rows(
  session: AsyncSession, company_id: UUID, asset: Mapping[str, Any], transition_date: str, components: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
  candidates = await list_transition_split_candidates(session, company_id, transition_date)
  candidate = next((row for row in candidates if row["asset_id"] == asset["id"]), None)
  if candidate is None:
    if asset["disposed_at"]:
      raise K3TransitionBlockedError("asset_disposed")
    raise K3TransitionBlockedError("asset_acquired_under_k3" if asset["acquisition_date"] >= transition_date else "asset_not_splittable")
  if candidate["status"] == "components":
    raise K3TransitionBlockedError("asset_has_components")
  if candidate["status"] == "later_depreciation_posted":
    raise K3TransitionBlockedError("later_depreciation_posted")
  figures = TransitionSplitFigures(candidate["cost"], candidate["accumulated"], depreciation_start_of(asset), transition_date)
  rows, errors = transition_split_rows(figures, components)
  if errors:
    raise AssetComponentsInvalidError(errors)
  return rows


def _refuse(error: RpcError) -> NoReturn:
  reason = k3_transition_block_from_rpc(error.message) if error.code == "PT409" else None
  if error.code == "23514" and re.search("locked|closed", error.message, re.IGNORECASE):
    reason = "period_locked"
  if reason:
    raise K3TransitionBlockedError(reason) from None
  if error.code == "P0002":
    raise AssetNotFoundError() from None
  raise RuntimeError(f"Kunde inte dela upp tillgången vid övergången till K3: {error.message}") from error
