"""The tax depreciation plan of a building or markanläggning (src/lib/bokslut/assets/building-tax-service.ts).

Stub (PLAN 4.10) for PUT /assets/{id}/tax-plan (assets.api.02); closing.api.10 ports the file. The schema and the error
classes are value stubs (RULINGS ruling 1), pinned by tests/parity/assets/test_parity_asset_values.py.
"""

from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.port_stub import PortStub
from api.common.zod import OMIT, ZBool, ZNumber, ZodModel, ZString, gt, lte, regex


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


async def set_asset_tax_plan(session: AsyncSession, company_id: UUID, asset_id: str, input_: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
  """Answers the asset; dry_run runs the same checks and answers the asset as it would read, nothing written."""
  raise PortStub("src/lib/bokslut/assets/building-tax-service.ts:setAssetTaxPlan")


async def load_building_tax_adjustment(session: AsyncSession, company_id: UUID | str, period: dict[str, Any]) -> dict[str, Any]:
  """INK2S 4.9 for the period (a fiscal_periods row): {net, lines, warnings}. `net` (Decimal) is the book depreciation and
  write-downs on fast egendom added back less the tax plan's deduction (IL 19-20 kap.). Stub for tax.api.01's INK2
  engine."""
  raise PortStub("src/lib/bokslut/assets/building-tax-service.ts:loadBuildingTaxAdjustment")
