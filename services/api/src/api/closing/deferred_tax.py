"""Uppskjuten skatt (K3 kap. 29): what the user states for a year and the year's movements
(src/lib/bokslut/tax-provision/deferred-tax-service.ts).

Stub (PLAN 4.10) for the deferred-tax and k3-transition routes of bookkeeping.api.13: the closing module ports the file.
The schemas and the refusal are owner-value stubs (RULINGS ruling 1), pinned to the TS by
tests/parity/bookkeeping/test_parity_bookkeeping_api13.py; every function raises PortStub.
"""

from decimal import Decimal
from typing import Annotated, Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.zod import RefineCtx, ZBool, ZMoney, ZodModel, ZString, gte, js_trim, lte, max_len, min_len, trim, zod_refine

type _BigAmount = Annotated[ZMoney, gte(-1_000_000_000_000), lte(1_000_000_000_000)]


class ManualDifferenceSchema(ZodModel):
  """A temporary difference entered by hand."""

  label: Annotated[ZString, trim(), min_len(1), max_len(200)]
  nature: Literal["asset", "liability"]
  carrying_amount: _BigAmount
  tax_value: _BigAmount


class DeferredTaxAssessmentSchema(ZodModel):
  """Whether the loss carried forward is recognised and why (K3 29.29), and the differences entered by hand."""

  loss_recognised: ZBool
  loss_reason: Annotated[ZString, trim(), max_len(2000)] | None = None
  manual_items: Annotated[list[ManualDifferenceSchema], max_len(100)]

  @zod_refine
  def _require_loss_reason(self) -> "DeferredTaxAssessmentSchema":
    """requireLossReason: a recognised loss carried forward needs the 29.29 judgement written down."""
    ctx = RefineCtx()
    if self.loss_recognised and not js_trim(self.loss_reason or ""):
      ctx.add("Beskriv vad som övertygande talar för att underskottet kan utnyttjas (K3 29.29).", ["loss_reason"])
    ctx.done()
    return self


class DeferredTaxNotApplicableError(Exception):
  code = "DEFERRED_TAX_NOT_APPLICABLE"

  def __init__(self) -> None:
    super().__init__("DEFERRED_TAX_NOT_APPLICABLE")


class DeferredTaxMovement(NamedTuple):
  """A deferred tax post's year, for the K3 note (ÅRL 5:36, K3 29.34-29.35)."""

  opening: Decimal
  change: Decimal
  closing: Decimal


async def load_deferred_tax_assessment(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """loadDeferredTaxAssessment: {loss_recognised, loss_reason, manual_items}."""
  raise PortStub("src/lib/bokslut/tax-provision/deferred-tax-service.ts:loadDeferredTaxAssessment")


async def save_deferred_tax_assessment(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/tax-provision/deferred-tax-service.ts:saveDeferredTaxAssessment")


async def deferred_tax_movements(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> Any:
  """deferredTaxMovements: the year's movements on 2240/1370 and per kind of temporary difference."""
  raise PortStub("src/lib/bokslut/tax-provision/deferred-tax-service.ts:deferredTaxMovements")
