"""Uppskjuten skatt (K3 kap. 29): what the user states for a year and the year's movements
(src/lib/bokslut/tax-provision/deferred-tax-service.ts).

Stub (PLAN 4.10) for the deferred-tax and k3-transition routes of bookkeeping.api.13: the closing module ports the file.
The schemas and the refusal are owner-value stubs (RULINGS ruling 1), pinned to the TS by
tests/parity/bookkeeping/test_parity_bookkeeping_api13.py; every function raises PortStub.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.zod import RefineCtx, ZBool, ZMoney, ZodModel, ZString, gte, js_trim, lte, max_len, min_len, trim, zod_refine
from api.money import round_ore
from api.tax.ink2.balances import amount_of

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


def closing_deficit_of(bolagsskatt: Mapping[str, Any] | None) -> Decimal:
  """The year's closing underskott from the bolagsskatt computation: a negative taxable result after the deficit brought forward
  (INK2S 4.14 a) rolls into the next year (IL 40 kap.). 0 when there is none."""
  taxable = amount_of(((bolagsskatt or {}).get("computation") or {}).get("taxableResult"))
  return round_ore(-taxable) if taxable < 0 else Decimal(0)


async def build_deferred_tax_proposal(session: AsyncSession, company_id: UUID, fiscal_period_id: str, options: dict[str, Any]) -> dict[str, Any] | None:
  """buildDeferredTaxProposal (options: closingDeficit): `{proposal, snapshot}` of a K3 year, None in a K2 year. The snapshot holds
  rate, closingDeficit, assessment, items, opening, closing, change and needsInputs."""
  raise PortStub("src/lib/bokslut/tax-provision/deferred-tax-service.ts:buildDeferredTaxProposal")


async def post_deferred_tax(session: Any, company_id: Any, user_id: Any, period: dict[str, Any], options: dict[str, Any]) -> Any:
  """Post the K3 kap. 29 uppskjuten skatt (options: closingDeficit) through commit_deferred_tax: the journal entry,
  or None when there is nothing to book."""
  raise PortStub("src/lib/bokslut/tax-provision/deferred-tax-service.ts:postDeferredTax")
