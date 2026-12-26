"""The INK2S 4.9 adjustment for one fiscal year, read from the register, the buildings' temporary differences for the K3
deferred tax, and the tax plan of a building or markanläggning (src/lib/bokslut/assets/building-tax-service.ts).

The adjustment is read by the INK2 declaration and by the bolagsskatt computation, so the tax booked and the tax declared
agree; its rules are asset_tax_plan's."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.closing import repository
from api.closing.asset_carrying_amount import load_carrying_amounts_at
from api.closing.asset_register import AssetNotFoundError
from api.closing.asset_service import get_asset, list_assets
from api.closing.asset_tax_plan import BuildingTaxAdjustment, building_tax_adjustment, is_tax_real_property, tax_plan_for_year, tax_value_at
from api.closing.asset_write_downs import effective_adjustments
from api.closing.plan_calendar import add_days_iso
from api.closing.settings_repository import bookkeeping_locked_through
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.zod import OMIT, ZBool, ZNumber, ZodModel, ZString, gt, lte, regex
from api.money import from_double, round_ore, to_double

_ZERO = Decimal(0)


async def load_building_tax_adjustment(session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any]) -> BuildingTaxAdjustment:
  """INK2S 4.9 for the period (a fiscal_periods row): the year's posted depreciation and net write-down on buildings,
  markanläggningar and mark against each asset's tax plan."""
  company_id = UUID(str(company_id))
  start, end = period["period_start"], period["period_end"]
  assets = [
    asset for asset in await list_assets(session, company_id) if is_tax_real_property(asset) and not (asset["disposed_at"] and asset["disposed_at"] < start)
  ]
  if not assets:
    return {"net": _ZERO, "lines": [], "warnings": []}
  schedules = await repository.posted_schedules_of_assets(
    session, company_id, [UUID(asset["id"]) for asset in assets], fiscal_period_id=UUID(str(period["id"]))
  )
  depreciation: dict[str, Decimal] = {}
  for row in schedules:
    depreciation[row["asset_id"]] = round_ore(depreciation.get(row["asset_id"], _ZERO) + row["planned_depreciation"])

  def book(asset: Mapping[str, Any]) -> Decimal:
    written_down = sum(
      (row["amount"] if row["kind"] == "impairment" else -row["amount"] for row in effective_adjustments(asset) if start <= row["adjustment_date"] <= end),
      _ZERO,
    )
    return round_ore(depreciation.get(asset["id"], _ZERO) + written_down)

  return building_tax_adjustment([(asset, book(asset)) for asset in assets], period)


@dataclass(frozen=True)
class BuildingTemporaryDifference:
  """A building's carrying amount and tax value at the balansdag (K3 29.14)."""

  asset_id: str
  name: str
  carrying_amount: Decimal
  tax_value: Decimal


async def load_building_temporary_differences(
  session: AsyncSession, company_id: UUID, period: Mapping[str, Any], *, year_start: str | None = None
) -> list[BuildingTemporaryDifference]:
  """The temporary differences of the buildings and markanläggningar with a tax plan, for the K3 deferred tax: the carrying
  amount at the balansdag (carrying_amount_at: per component for a component asset) against the tax value (mark at cost, the
  rest on its tax plan). Assets without a tax plan are left out: their tax value is not known.

  `year_start`: the first day of the fiscal year the figures belong to, for which plans reach it (default period_start)."""
  end = period["period_end"]
  planned = [
    (asset, plan)
    for asset in await list_assets(session, company_id)
    if is_tax_real_property(asset)
    and asset["acquisition_date"] <= end
    and not (asset["disposed_at"] and asset["disposed_at"] <= end)
    and (plan := tax_plan_for_year(asset, year_start or period["period_start"]))
  ]
  carrying = await load_carrying_amounts_at(session, company_id, [asset for asset, _ in planned], end)
  return [
    BuildingTemporaryDifference(
      asset_id=asset["id"],
      name=asset["name"],
      carrying_amount=carrying[asset["id"]],
      # The mark part is held at cost for tax as in the books.
      tax_value=round_ore(round_ore(asset["acquisition_cost"]) - plan.basis + tax_value_at(plan, end)),
    )
    for asset, plan in planned
  ]


class TaxPlanSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  # Percent a year; None clears the plan.
  tax_depreciation_rate: Annotated[ZNumber, gt(0), lte(100)] | None
  tax_depreciation_from: Annotated[ZString, regex(ISO_DATE_RE)] | None = None
  tax_primary_allowance: ZBool = OMIT


class AssetTaxPlanInvalidError(Exception):
  """A tax plan the asset cannot carry (400 INVALID_TAX_PLAN), with the Swedish reason."""

  code = "INVALID_TAX_PLAN"
  name = "AssetTaxPlanInvalidError"


class AssetTaxPlanLockedError(Exception):
  """A tax plan a closed or locked year was declared with (409 TAX_PLAN_USED_BY_CLOSED_YEAR)."""

  code = "TAX_PLAN_USED_BY_CLOSED_YEAR"
  name = "AssetTaxPlanLockedError"

  def __init__(self) -> None:
    super().__init__(
      "Den skattemässiga avskrivningsplanen har använts för ett räkenskapsår som är stängt eller låst, och det årets "
      + "deklaration (INK2S 4.9) får inte ändras i efterhand. Planen kan därför inte ändras eller tas bort här."
    )


@contextmanager
def _failing_as(message: str) -> Iterator[None]:
  try:
    yield
  except DBAPIError as error:
    raise RuntimeError(f"{message}: {pg_error_message(error)}") from error


async def _tax_plan_reaches_from(session: AsyncSession, company_id: UUID) -> str | None:
  """The first day a plan stated now reaches: the day after the last fiscal year that is closed, locked or behind the
  company lock date, or None when no year is. The database sets tax_plan_applies_from by the same rule
  (set_asset_tax_plan_applies_from); read here for a dry run, which writes nothing."""
  with _failing_as("Kunde inte läsa räkenskapsåren"):
    periods = await repository.fiscal_period_states(session, company_id)
  with _failing_as("Kunde inte läsa låsdatumet"):
    lock = await bookkeeping_locked_through(session, company_id)
  done = [
    row["period_end"] for row in periods if row["is_closed"] or row["locked_at"] or row["closing_entry_id"] or (lock is not None and row["period_end"] <= lock)
  ]
  return add_days_iso(max(done), 1) if done else None


async def set_asset_tax_plan(session: AsyncSession, company_id: UUID, asset_id: str, input_: Mapping[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
  """State a building's or markanläggning's tax plan (IL 19 kap. 5-5 a §§, 20 kap. 5 §). Not part of the book basis. It
  reaches only fiscal years that are still open when it is stated (tax_plan_applies_from, set by the database), so INK2S 4.9
  and the deferred tax of a closed or locked year never move; once a year it reached is closed or locked, the plan is fixed
  (AssetTaxPlanLockedError).

  dry_run: the same checks; answers the asset as it would read, nothing written."""
  asset = await get_asset(session, company_id, asset_id)
  if asset is None:
    raise AssetNotFoundError()
  if asset["category"] not in ("building", "land_improvement"):
    raise AssetTaxPlanInvalidError("En skattemässig avskrivningsplan anges för byggnader och markanläggningar (IL 19 och 20 kap.).")
  rate = None if input_["tax_depreciation_rate"] is None else from_double(to_double(input_["tax_depreciation_rate"]))
  if asset["category"] == "land_improvement" and rate is not None and rate > 10:
    raise AssetTaxPlanInvalidError("En markanläggning skrivs av med högst fem procent per år, tio för täckdiken och skogsvägar (IL 20 kap. 5 §).")
  start = input_.get("tax_depreciation_from")
  if start and start < asset["acquisition_date"]:
    raise AssetTaxPlanInvalidError("Den skattemässiga avskrivningen kan inte börja före anskaffningsdatum.")
  primary = input_.get("tax_primary_allowance") is True
  if primary and asset["category"] != "building":
    raise AssetTaxPlanInvalidError("Primäravdrag görs bara för hyreshus (IL 19 kap. 5 a §).")
  plan = {
    "tax_depreciation_rate": rate,
    "tax_depreciation_from": None if rate is None else start,
    "tax_primary_allowance": rate is not None and primary,
  }
  if all(asset[name] == value for name, value in plan.items()):
    return asset
  reaches_from = await _tax_plan_reaches_from(session, company_id)
  applied_from = asset["tax_plan_applies_from"]
  if applied_from and reaches_from and applied_from < reaches_from:
    raise AssetTaxPlanLockedError()
  if dry_run:
    return {**asset, **plan, "tax_plan_applies_from": None if rate is None else reaches_from or applied_from or asset["acquisition_date"]}
  try:
    async with session.begin_nested():
      await repository.update_asset(session, company_id, UUID(asset_id), plan)
  except DBAPIError as error:
    if pg_error_message(error) == "TAX_PLAN_USED_BY_CLOSED_YEAR":
      raise AssetTaxPlanLockedError() from error
    raise RuntimeError(f"Kunde inte spara den skattemässiga avskrivningsplanen: {pg_error_message(error)}") from error
  return await get_asset(session, company_id, asset_id) or asset
