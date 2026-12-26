"""Uppskjuten skatt (K3 kap. 29): what the user states for a year and the year's movements
(src/lib/bokslut/tax-provision/deferred-tax-service.ts).

Partly a stub (PLAN 4.10) for the deferred-tax routes of bookkeeping.api.13: the assessment, the proposal, the posting and the
movements raise PortStub until closing.api.16 ports them. The ledger's balances and the year's items (deferred_tax_balances,
deferred_tax_items) came with the transition to K3 (closing.api.15); the arithmetic is in deferred_tax_rules.py. The schemas and
the refusal are pinned to the TS by tests/parity/bookkeeping/test_parity_bookkeeping_api13.py.
"""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing.deferred_tax_rules import (
  DEFERRED_TAX_ASSET_ACCOUNT,
  DEFERRED_TAX_LIABILITY_ACCOUNT,
  DeferredTaxBalances,
  TemporaryDifferenceInput,
  deferred_tax_item,
  loss_carryforward_difference,
)
from api.common.port_stub import PortStub
from api.common.zod import RefineCtx, ZBool, ZMoney, ZodModel, ZString, gte, js_trim, lte, max_len, min_len, trim, zod_refine
from api.money import round_ore
from api.reports import service as reports
from api.tax.ink2.balances import amount_of
from api.tax.ink2.corporate_tax import BOLAGSSKATT_RATE

_HALF_ORE = Decimal("0.005")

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


async def deferred_tax_balances(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> tuple[DeferredTaxBalances, DeferredTaxBalances]:
  """What the ledger holds on 2240 and 1370: (at the start of the year, at the balansdag before this year's posting)."""
  rows = (await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include"))["rows"]

  def debit_balance(account: str, side: Literal["opening", "closing"]) -> Decimal:
    row = next((row for row in rows if row["account_number"] == account), None)
    return round_ore(row[f"{side}_debit"] - row[f"{side}_credit"]) if row else Decimal(0)

  def held(side: Literal["opening", "closing"]) -> DeferredTaxBalances:
    return DeferredTaxBalances(-debit_balance(DEFERRED_TAX_LIABILITY_ACCOUNT, side), debit_balance(DEFERRED_TAX_ASSET_ACCOUNT, side))

  return held("opening"), held("closing")


def deferred_tax_items(
  assessment: Mapping[str, Any],
  closing_deficit: Decimal,
  rate: float = BOLAGSSKATT_RATE,
  computed: Iterable[TemporaryDifferenceInput] = (),
) -> list[dict[str, Any]]:
  """The temporary differences of the year. `computed`: those the register computes, the buildings on their tax plan. A loss
  carried forward counts only when it is judged recoverable (29.29)."""
  differences = list(computed)
  if assessment["loss_recognised"] and closing_deficit > _HALF_ORE:
    differences.append(loss_carryforward_difference(closing_deficit, assessment["loss_reason"]))
  differences += [
    TemporaryDifferenceInput("manual", manual["label"], manual["nature"], manual["carrying_amount"], manual["tax_value"])
    for manual in assessment["manual_items"]
  ]
  items = [deferred_tax_item(difference, rate) for difference in differences]
  return [item for item in items if abs(item["deferred_tax"]) >= _HALF_ORE]


async def build_deferred_tax_proposal(session: AsyncSession, company_id: UUID, fiscal_period_id: str, options: dict[str, Any]) -> dict[str, Any] | None:
  """buildDeferredTaxProposal (options: closingDeficit): `{proposal, snapshot}` of a K3 year, None in a K2 year. The snapshot holds
  rate, closingDeficit, assessment, items, opening, closing, change and needsInputs."""
  raise PortStub("src/lib/bokslut/tax-provision/deferred-tax-service.ts:buildDeferredTaxProposal")


async def post_deferred_tax(session: Any, company_id: Any, user_id: Any, period: dict[str, Any], options: dict[str, Any]) -> Any:
  """Post the K3 kap. 29 uppskjuten skatt (options: closingDeficit) through commit_deferred_tax: the journal entry,
  or None when there is nothing to book."""
  raise PortStub("src/lib/bokslut/tax-provision/deferred-tax-service.ts:postDeferredTax")
