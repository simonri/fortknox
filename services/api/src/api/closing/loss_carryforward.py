"""The underskottsregister (IL 40 kap.): the deficit carried forward per fiscal year
(src/lib/bokslut/loss-carryforward/register.ts and schemas.ts; the proposal is api.closing.service).

Stub (PLAN 4.10) for the tax-loss-carryforwards routes of bookkeeping.api.13, apart from load_register_deficit (ported early by
closing.api.08): closing.api.15 ports the files. The save
body is an owner-value stub (RULINGS ruling 1), pinned to schemas.ts by
tests/parity/bookkeeping/test_parity_bookkeeping_api13.py; every other function raises PortStub and answers an OperationOutcome
on an OperationContext.
"""

from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.common.invariants.zod import IsoDateSchema
from api.common.port_stub import PortStub
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZodModel, ZString, gte, lte, max_len, trim, uuid, zod_refine
from api.money import round_ore

# Where a year's deficit brought forward (4.14 a) came from.
type LossCarryforwardSource = Literal["manual", "ink2_history", "tax_assessment", "computed"]

LOSS_CARRYFORWARD_NOTE_MAX = 2000

type _Amount = Annotated[ZMoney, gte(0), lte(1_000_000_000_000)]
type _SignedAmount = Annotated[ZMoney, gte(-1_000_000_000_000), lte(1_000_000_000_000)]
type _Uuid = Annotated[ZString, uuid()]


class OwnershipChangeSchema(ZodModel):
  """An ownership change that triggers a spärr: the day the controlling interest changed hands (IL 40 kap. 10-12 §§), the
  beloppsspärr with its utgift and kapitaltillskott (40:15-16), the koncernbidragsspärr with the last fiscal year it
  covers (40:18, default the change year + 5)."""

  model_config = ConfigDict(extra="forbid")

  date: IsoDateSchema
  amount_block: ZBool
  acquisition_cost: _Amount | None = None
  capital_contributions: _Amount = OMIT
  group_block: ZBool
  group_block_last_year: Annotated[ZInt, gte(1900), lte(2200)] | None = None

  @zod_refine
  def _some_block(self) -> "OwnershipChangeSchema":
    ctx = RefineCtx()
    if not (self.amount_block or self.group_block):
      ctx.add("Välj minst en spärr", ["amount_block"])
    ctx.done()
    return self


class SaveLossCarryforwardSchema(ZodModel):
  """One year of the underskottsregister as every door takes it. The 4.14 b and 4.14 c reductions are computed from the
  ownership change and the year's result unless stated here."""

  model_config = ConfigDict(extra="forbid")

  fiscal_period_id: _Uuid
  brought_forward: _Amount
  source: LossCarryforwardSource
  result_before_deficit: _SignedAmount | None = None
  group_contributions_received: _Amount = OMIT
  amount_block_reduction: _Amount | None = None
  group_block_reduction: _Amount | None = None
  ownership_change: OwnershipChangeSchema | None = None
  note: Annotated[ZString, trim(), max_len(LOSS_CARRYFORWARD_NOTE_MAX)] | None = None
  document_id: _Uuid | None = None
  tax_assessment_notice_id: _Uuid | None = None


async def list_loss_carryforwards(ctx: Any) -> Any:
  """listLossCarryforwards: `{tax_loss_carryforwards: [...]}`, every year oldest first, each checked against the year
  before it."""
  raise PortStub("src/lib/bokslut/loss-carryforward/register.ts:listLossCarryforwards")


async def get_loss_carryforward(ctx: Any, id_: str) -> Any:
  """getLossCarryforward: one year; LOSS_CARRYFORWARD_NOT_FOUND also for an id that is no uuid."""
  raise PortStub("src/lib/bokslut/loss-carryforward/register.ts:getLossCarryforward")


async def save_loss_carryforward(ctx: Any, input_: dict[str, Any], *, dry_run: bool = False) -> Any:
  """saveLossCarryforward: insert or replace the year by fiscal_period_id; `created` on the outcome of a new one."""
  raise PortStub("src/lib/bokslut/loss-carryforward/register.ts:saveLossCarryforward")


async def load_register_deficit(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any] | None:
  """loadRegisterDeficit: the register's row for a fiscal year, None when the year has none. `deductible` is what the year deducts:
  4.14 a (broughtForward) less the spärrar on 4.14 b (amountBlockReduction) and 4.14 c (groupBlockReduction)."""
  row = await repository.loss_carryforward_of_period(session, company_id, UUID(str(fiscal_period_id)))
  if row is None:
    return None
  blocked = row.amount_block_reduction + row.group_block_reduction
  return {
    "taxLossCarryforwardId": str(row.id),
    "broughtForward": row.brought_forward,
    "amountBlockReduction": row.amount_block_reduction,
    "groupBlockReduction": row.group_block_reduction,
    "deductible": round_ore(max(Decimal(0), row.brought_forward - blocked)),
    "source": str(row.source),
  }
