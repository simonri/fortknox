"""The K3 component register of one asset (BFNAR 2012:1 17.4-17.5A, 17.21A; src/lib/bokslut/assets/component-service.ts):
add a tillkommande component, re-estimate or correct one, remove one that never reached the books, and replace one.

Registering, changing and removing a component post nothing: the expenditure is already on the asset account (a supplier
invoice or bank row), as for create_asset. The database guards the history (guard_asset_components): a component's cost,
dates and opening lock once its plan has posted, a posted component cannot be removed, and the asset row's cost and
opening are always its components' sum.

A replacement posts one voucher (commit_asset_component_replacement; its figures are asset_component_replacement's) and
registers the replacing component in the same transaction.

`input_` and `patch` are the parsed bodies of the schemas in api.closing.service: only the keys the caller sent."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.link_stamp import link_basis_columns
from api.closing import repository
from api.closing.asset_component_history import load_component_splits
from api.closing.asset_component_replacement import (
  AssetComponentNotFoundError,
  AssetComponentReplacementBlockedError,
  active_component,
  build_component_replacement_plan,
  component_replacement_business_event,
  validate_component,
)
from api.closing.asset_disposal import AssetAlreadyDisposedError
from api.closing.asset_k3_components import amount_of
from api.closing.asset_register import AssetComponentsInvalidError, AssetNotFoundError, component_columns, stored_component_columns
from api.closing.asset_service import component_writes, get_asset
from api.closing.component_depreciation import components_of, has_components
from api.money import round_ore

__all__ = [
  "AssetComponentNotFoundError",
  "AssetComponentReplacementBlockedError",
  "add_asset_component",
  "delete_asset_component",
  "preview_component_replacement",
  "replace_asset_component",
  "update_asset_component",
]

_WRITE_FAILED = "Failed to write the component register"
# What a patch may clear with None; None leaves any other field as it is.
_CLEARABLE = ("useful_life_months", "depreciation_start_date", "opening_depreciation_date")


async def load_active_asset(session: AsyncSession, company_id: UUID, asset_id: str) -> dict[str, Any]:
  """The asset, refused when it is unknown or disposed of."""
  asset = await get_asset(session, company_id, asset_id)
  if asset is None:
    raise AssetNotFoundError()
  if asset["disposed_at"]:
    raise AssetAlreadyDisposedError()
  return asset


async def add_asset_component(session: AsyncSession, company_id: UUID, user_id: UUID, asset_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Register a tillkommande component (K3 17.5: an added part is capitalised as a component of its own); answers the
  asset. The asset must already be split into components: splitting one goes through the full list (update_asset's
  k3_components), so the components cover the whole cost."""
  asset = await load_active_asset(session, company_id, asset_id)
  if not has_components(asset):
    raise AssetComponentsInvalidError(["Tillgången har inga komponenter. Dela upp hela anskaffningsvärdet på komponenter först."])
  validate_component(asset, input_)
  sort_order = max(0, *(component.sort_order + 1 for component in components_of(asset)))
  row = {"user_id": user_id, "company_id": company_id, "asset_id": UUID(asset["id"]), **component_columns(input_, asset["acquisition_date"], sort_order)}
  with component_writes(asset, _WRITE_FAILED):
    async with session.begin_nested():
      await repository.insert_asset_components(session, [row])
  return await get_asset(session, company_id, asset_id) or asset


async def update_asset_component(session: AsyncSession, company_id: UUID, asset_id: str, component_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
  """Change a component; answers the asset. Name, useful life and salvage value are estimates applied from now on (K3
  10.9-10.10); cost, dates and opening are the basis and lock once the component's plan has posted (storno first), so only
  the fields that changed are written."""
  asset = await load_active_asset(session, company_id, asset_id)
  held = stored_component_columns(active_component(asset, component_id))
  merged = held | {column: value for column, value in patch.items() if column in held and (value is not None or column in _CLEARABLE)}
  validate_component(asset, merged)
  desired = component_columns(merged, asset["acquisition_date"], held["sort_order"])
  changes = {column: value for column, value in desired.items() if value != held[column]}
  if not changes:
    return asset
  with component_writes(asset, _WRITE_FAILED):
    async with session.begin_nested():
      await repository.update_asset_component(session, company_id, UUID(asset["id"]), UUID(component_id), changes)
  return await get_asset(session, company_id, asset_id) or asset


async def delete_asset_component(session: AsyncSession, company_id: UUID, asset_id: str, component_id: str) -> dict[str, Any]:
  """Remove a component that never reached the books (a data-entry mistake); answers the asset."""
  asset = await load_active_asset(session, company_id, asset_id)
  active_component(asset, component_id)
  with component_writes(asset, _WRITE_FAILED):
    async with session.begin_nested():
      await repository.delete_asset_components(session, company_id, UUID(asset["id"]), [UUID(component_id)])
  return await get_asset(session, company_id, asset_id) or asset


async def preview_component_replacement(session: AsyncSession, company_id: UUID, asset_id: str, component_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """{asset, fiscal_period, plan} of the replacement (build_component_replacement_plan) without writing anything, so what
  an approver sees is what replace_asset_component books, refusals included."""
  asset = await load_active_asset(session, company_id, asset_id)
  try:
    periods = await repository.fiscal_period_spans(session, company_id)
    schedules = await repository.asset_depreciation_schedules(session, company_id, UUID(asset["id"]))
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to load the replacement context: {error}") from error
  splits = await load_component_splits(session, company_id, [row["id"] for row in schedules if row["journal_entry_id"]])
  planned = build_component_replacement_plan(asset=asset, component_id=component_id, input_=input_, periods=periods, schedules=schedules, splits=splits)
  return {"asset": asset, **planned}


async def replace_asset_component(
  session: AsyncSession, company_id: UUID, user_id: UUID, asset_id: str, component_id: str, input_: Mapping[str, Any]
) -> dict[str, Any]:
  """Post the replacement; answers {asset, entry, new_component_id, plan}."""
  preview = await preview_component_replacement(session, company_id, asset_id, component_id, input_)
  asset, plan, replaced_at = preview["asset"], preview["plan"], input_["replaced_at"]
  draft = await posting_port.draft_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: component_replacement_business_event(asset["id"], replaced_at, link_basis_columns("user_created")),
    input_={
      "fiscal_period_id": preview["fiscal_period"]["id"],
      "entry_date": replaced_at,
      "description": f"Utbyte av komponent: {asset['name']}, {plan['component_name']}",
      "source_type": "system",
      "lines": plan["lines"],
    },
  )
  register = {
    "asset_id": asset["id"],
    "component_id": component_id,
    "derecognised_at": replaced_at,
    "depreciation_to_date": plan["depreciation_to_date"],
    "accumulated_cleared": plan["accumulated_cleared"],
    "new_component": _new_component(plan["new_component"]),
  }
  committed = await posting_port.commit_sql_posting(session, company_id, user_id, fn="commit_asset_component_replacement", args=[draft, register])
  return {
    "asset": await get_asset(session, company_id, asset_id) or asset,
    "entry": committed["entry"],
    "new_component_id": committed["newComponentId"],
    "plan": plan,
  }


def _new_component(component: Mapping[str, Any] | None) -> dict[str, Any] | None:
  if not component:
    return None
  cost: Decimal = component["cost"]
  return {
    "name": component["name"].strip(),
    "cost": round_ore(cost),
    "useful_life_months": component["useful_life_months"],
    "salvage_value": round_ore(amount_of(component.get("salvage_value"))),
    "acquisition_date": component.get("acquisition_date"),
    "depreciation_start_date": component.get("depreciation_start_date"),
  }
