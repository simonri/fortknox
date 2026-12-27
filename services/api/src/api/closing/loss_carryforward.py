"""The underskottsregister (IL 40 kap., tax_loss_carryforwards): one row per company and räkenskapsår, read in fiscal-year order so
each year can be checked against the one before it: the previous year's carried-forward deficit is this year's 4.14 a, and a
koncernbidragsspärr carries its pool from year to year (src/lib/bokslut/loss-carryforward/register.ts and schemas.ts). The
arithmetic is loss_carryforward_calculator; this module loads, checks, stores and explains.

Every door goes through here: the dashboard routes, the v1 endpoints and the MCP tools. Each refuses while BOLAGET_COMPANY_IDS
leaves the company out, and for a legal form that does not file INK2.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.closing import loss_carryforward_repository as register
from api.closing import repository
from api.closing.loss_carryforward_calculator import (
  AmountBlock,
  GroupBlock,
  LossYear,
  LossYearInput,
  LossYearWarningCode,
  amount_block_limit,
  compute_loss_year,
  default_group_block_last_year,
)
from api.closing.plan_calendar import add_days_iso
from api.closing.rows import uuid_or_none
from api.common.invariants.zod import IsoDateSchema
from api.common.switches.loss_carryforward_switch import loss_carryforward_enabled_for
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZodModel, ZString, gte, js_trim, lte, max_len, trim, uuid, zod_refine
from api.companies.entity_type import resolve_company_entity_type, uses_ink2
from api.money import equal_ore, round_ore, to_double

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

  date: IsoDateSchema = Field(description="The day the controlling interest changed hands (IL 40 kap. 10-12 §§); inside the fiscal year.")
  amount_block: ZBool = Field(description="Whether the change triggers a beloppsspärr (40:10-12, 15).")
  acquisition_cost: _Amount | None = Field(None, description="Beloppsspärr: utgiften för att förvärva det bestämmande inflytandet (40:15).")
  capital_contributions: _Amount = Field(
    OMIT, description="Beloppsspärr: kapitaltillskott that reduce the utgift, made at most two beskattningsår before the change year (40:16)."
  )
  group_block: ZBool = Field(description="Whether the change triggers a koncernbidragsspärr (40:10, 14, 18).")
  group_block_last_year: Annotated[ZInt, gte(1900), lte(2200)] | None = Field(
    None, description="The last fiscal year the koncernbidragsspärr covers, as the calendar year it ends in. Default: the change year + 5 (40:18)."
  )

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

  fiscal_period_id: _Uuid = Field(description="The fiscal year (fiscal_period_id).")
  brought_forward: _Amount = Field(description="INK2S 4.14 a: the whole deficit brought forward from the previous year, spärrat or not.")
  source: LossCarryforwardSource = Field(
    description="Where brought_forward comes from: manual, ink2_history (the previous year's declaration), "
    + "tax_assessment (the slutskattebesked) or computed (the previous year in this register)."
  )
  result_before_deficit: _SignedAmount | None = Field(
    None, description="The year's result on INK2S before 4.14 (4.1 to 4.13); negative for a deficit. Omit while unknown."
  )
  group_contributions_received: _Amount = Field(OMIT, description="Koncernbidrag in that result the koncernbidragsspärr keeps out (40:18-19). Default 0.")
  amount_block_reduction: _Amount | None = Field(
    None, description="A stated 4.14 b (40:17 a, ackord, konkurs or a checked figure). Omit to compute the beloppsspärr."
  )
  group_block_reduction: _Amount | None = Field(None, description="A stated 4.14 c. Omit to compute the koncernbidragsspärr.")
  ownership_change: OwnershipChangeSchema | None = Field(
    None, description="An ownership change in this fiscal year that triggers a spärr. Omit when there is none."
  )
  note: Annotated[ZString, trim(), max_len(LOSS_CARRYFORWARD_NOTE_MAX)] | None = None
  document_id: _Uuid | None = Field(None, description="An archive document backing the figures (document_id).")
  tax_assessment_notice_id: _Uuid | None = Field(None, description="The slutskattebesked the figures come from (tax_assessment_notice_id).")


type LossCarryforwardWarningCode = (
  LossYearWarningCode
  | Literal[
    # 4.14 a differs from what the previous year in the register carries forward.
    "brought_forward_differs",
    # The stored figures differ from what the register computes today (an earlier year changed): save the year again.
    "recompute_differs",
  ]
)

_WARNING_TEXT: dict[LossCarryforwardWarningCode, tuple[str, str]] = {
  "amount_block_missing_cost": (
    "Beloppsspärren är inte beräknad: ange utgiften för förvärvet av det bestämmande inflytandet. Inget har dragits bort.",
    "The amount block is not computed: enter the cost of acquiring the controlling interest. Nothing has been deducted.",
  ),
  "amount_block_manual_differs": (
    "Angiven reduktion på 4.14 b skiljer sig från den beräknade beloppsspärren.",
    "The stated reduction on 4.14 b differs from the computed amount block.",
  ),
  "group_block_missing_result": (
    "Koncernbidragsspärren är inte beräknad: ange årets resultat före underskottsavdrag.",
    "The group contribution block is not computed: enter the year's result before the deficit deduction.",
  ),
  "group_block_missing_pool": (
    "Koncernbidragsspärren är inte beräknad: föregående räkenskapsår saknas i registret.",
    "The group contribution block is not computed: the previous fiscal year is missing from the register.",
  ),
  "group_block_manual_differs": (
    "Angiven reduktion på 4.14 c skiljer sig från den beräknade koncernbidragsspärren.",
    "The stated reduction on 4.14 c differs from the computed group contribution block.",
  ),
  "brought_forward_differs": (
    "Underskottet från föregående år skiljer sig från vad föregående år i registret för vidare.",
    "The deficit brought forward differs from what the previous year in the register carries forward.",
  ),
  "recompute_differs": (
    "Ett tidigare år har ändrats sedan året sparades: spara året igen så räknas det om.",
    "An earlier year changed after this year was saved: save the year again to recompute it.",
  ),
}


@dataclass(frozen=True, slots=True)
class _Year:
  """A row of the register with its fiscal period {id, name, period_start, period_end}."""

  row: dict[str, Any]
  period: dict[str, Any]

  @property
  def fiscal_year(self) -> int:
    """The calendar year the fiscal year ends in (the inkomstår on INK2)."""
    return int(self.period["period_end"][:4])

  def follows(self, previous: "_Year") -> bool:
    return add_days_iso(previous.period["period_end"], 1) == self.period["period_start"]


def _warning(code: LossCarryforwardWarningCode, amount: Decimal | None = None) -> dict[str, Any]:
  """`amount` is the amount the warning is about, when it names one."""
  message_sv, message_en = _WARNING_TEXT[code]
  return {"code": code, "message_sv": message_sv, "message_en": message_en, **({} if amount is None else {"amount": amount})}


def _group_block_for(chain: Sequence[_Year], index: int) -> GroupBlock | None:
  """The koncernbidragsspärr of the year at `index`: that of its own change, or of an earlier change whose window it is inside
  (the pool is what the immediately preceding year's 4.14 c kept back)."""
  year = chain[index]
  if year.row["group_block_applies"]:
    return GroupBlock("change_year")
  change = next((earlier.row for earlier in reversed(chain[:index]) if earlier.row["group_block_applies"]), None)
  if change is None or change["group_block_last_year"] is None or change["group_block_last_year"] < year.fiscal_year:
    return None
  previous = chain[index - 1]
  return GroupBlock("continuing", previous.row["group_block_reduction"] if year.follows(previous) else None)


def _compute(chain: Sequence[_Year], index: int) -> LossYear:
  row = chain[index].row
  return compute_loss_year(
    LossYearInput(
      brought_forward=row["brought_forward"],
      result_before_deficit=row["result_before_deficit"],
      group_contributions_received=row["group_contributions_received"],
      amount_block=AmountBlock(row["acquisition_cost"], row["capital_contributions"]) if row["amount_block_applies"] else None,
      group_block=_group_block_for(chain, index),
      manual_amount_block_reduction=row["amount_block_reduction"] if row["amount_block_manual"] else None,
      manual_group_block_reduction=row["group_block_reduction"] if row["group_block_manual"] else None,
    )
  )


def _same_amount(a: Decimal | None, b: Decimal | None) -> bool:
  return a is b if a is None or b is None else equal_ore(a, b)


def _warnings(chain: Sequence[_Year], index: int) -> list[dict[str, Any]]:
  year, computed = chain[index], _compute(chain, index)
  row = year.row
  warnings = [_warning(code) for code in computed.warnings]
  if index > 0 and year.follows(chain[index - 1]):
    carried = chain[index - 1].row["carried_forward"]
    if carried is not None and not equal_ore(carried, row["brought_forward"]):
      warnings.append(_warning("brought_forward_differs", carried))
  if not (
    equal_ore(row["amount_block_reduction"], computed.amount_block_reduction)
    and equal_ore(row["group_block_reduction"], computed.group_block_reduction)
    and _same_amount(row["carried_forward"], computed.carried_forward)
  ):
    warnings.append(_warning("recompute_differs", computed.carried_forward))
  return warnings


def _ownership_change(row: Mapping[str, Any]) -> dict[str, Any] | None:
  """`amount_block_limit` is 300 % of the utgift less tillskott (40:15-16), when the utgift is known."""
  if not row["ownership_change_date"]:
    return None
  cost = row["acquisition_cost"]
  return {
    "date": row["ownership_change_date"],
    "source": row["ownership_change_source"] or "manual",
    "amount_block": row["amount_block_applies"],
    "acquisition_cost": cost,
    "capital_contributions": row["capital_contributions"],
    "amount_block_limit": amount_block_limit(cost, row["capital_contributions"]) if row["amount_block_applies"] and cost is not None else None,
    "group_block": row["group_block_applies"],
    "group_block_last_year": row["group_block_last_year"],
  }


def _view(chain: Sequence[_Year], index: int) -> dict[str, Any]:
  """LossCarryforwardView: the stored year, checked against the one before it. `deductible` is 4.14 a less 4.14 b and 4.14 c,
  `taxable_result` INK2S 4.15 when positive and 4.16 when negative, `group_block_active` whether a koncernbidragsspärr covers the
  year (its own change or an earlier one)."""
  year = chain[index]
  row, period, result = year.row, year.period, year.row["result_before_deficit"]
  deductible = _deductible(row["brought_forward"], row["amount_block_reduction"], row["group_block_reduction"])
  return {
    "tax_loss_carryforward_id": row["id"],
    "fiscal_period_id": row["fiscal_period_id"],
    "fiscal_period": {"name": period["name"], "period_start": period["period_start"], "period_end": period["period_end"]},
    "fiscal_year": year.fiscal_year,
    "brought_forward": row["brought_forward"],
    "source": row["source"],
    "result_before_deficit": result,
    "group_contributions_received": row["group_contributions_received"],
    "amount_block_reduction": row["amount_block_reduction"],
    "amount_block_manual": row["amount_block_manual"],
    "group_block_reduction": row["group_block_reduction"],
    "group_block_manual": row["group_block_manual"],
    "deductible": deductible,
    "taxable_result": None if result is None else round_ore(result - deductible),
    "carried_forward": row["carried_forward"],
    "ownership_change": _ownership_change(row),
    "group_block_active": _group_block_for(chain, index) is not None,
    "note": row["note"],
    "document_id": row["document_id"],
    "tax_assessment_notice_id": row["tax_assessment_notice_id"],
    "updated_at": row["updated_at"],
    "warnings": _warnings(chain, index),
  }


async def _load_chain(session: AsyncSession, company_id: UUID) -> list[_Year]:
  return [_Year(row, period) for row, period in await register.register_rows(session, company_id)]


async def load_fiscal_period(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any] | None:
  """{id, name, period_start, period_end} of a fiscal year of the company, None for any other id."""
  id_ = uuid_or_none(fiscal_period_id)
  return await register.fiscal_period(session, company_id, id_) if id_ else None


async def register_gate(session: AsyncSession, company_id: UUID) -> OperationOutcome | None:
  """The switch and the legal form: the register is for companies that file INK2. The refusal, or None when it is open."""
  if not loss_carryforward_enabled_for(str(company_id)):
    return _refused("LOSS_CARRYFORWARD_UNAVAILABLE")
  if not uses_ink2(await resolve_company_entity_type(session, company_id)):
    return _refused("LOSS_CARRYFORWARD_FORM_UNSUPPORTED")
  return None


def _refused(code: str, **details: str) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details or None)


async def list_loss_carryforwards(ctx: OperationContext) -> OperationOutcome:
  """`{tax_loss_carryforwards: [...]}`: every year in the register, oldest first, each checked against the one before it."""
  if refusal := await register_gate(ctx.session, ctx.company_id):
    return refusal
  chain = await _load_chain(ctx.session, ctx.company_id)
  return OperationOutcome(ok=True, data={"tax_loss_carryforwards": [_view(chain, index) for index in range(len(chain))]})


async def get_loss_carryforward(ctx: OperationContext, id_: str) -> OperationOutcome:
  """One year of the register by its id; LOSS_CARRYFORWARD_NOT_FOUND also for an id that is no uuid."""
  if refusal := await register_gate(ctx.session, ctx.company_id):
    return refusal
  chain = await _load_chain(ctx.session, ctx.company_id)
  index = next((i for i, year in enumerate(chain) if year.row["id"] == id_), None)
  return _refused("LOSS_CARRYFORWARD_NOT_FOUND") if index is None else OperationOutcome(ok=True, data=_view(chain, index))


async def save_loss_carryforward(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Save one fiscal year of the register (insert or replace by fiscal_period_id; `created` on the outcome of a new one). The
  4.14 b and 4.14 c reductions are computed from the ownership change and the year's result unless stated, and the deficit carried
  forward is computed from them; a dry run answers what would be stored and writes nothing."""
  session, company_id = ctx.session, ctx.company_id
  if refusal := await register_gate(session, company_id):
    return refusal
  period = await load_fiscal_period(session, company_id, input_["fiscal_period_id"])
  if period is None:
    return _refused("FISCAL_PERIOD_NOT_FOUND", fiscal_period_id=input_["fiscal_period_id"])
  if refusal := await _input_refusal(session, company_id, input_, period):
    return refusal

  chain = await _load_chain(session, company_id)
  existing = next((year for year in chain if year.period["id"] == period["id"]), None)
  # Compute this year in its place in the register, then store what it says.
  draft = _Year(_draft_row(input_, period, existing.row["id"] if existing else None), period)
  chain = sorted([*(year for year in chain if year is not existing), draft], key=lambda year: year.period["period_start"])
  index = chain.index(draft)
  computed = _compute(chain, index)
  draft.row.update(
    amount_block_reduction=computed.amount_block_reduction, group_block_reduction=computed.group_block_reduction, carried_forward=computed.carried_forward
  )
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview=_view(chain, index))

  try:
    async with session.begin_nested():
      saved = await register.save_register_row(session, company_id, ctx.user_id, UUID(period["id"]), _column_types(draft.row))
  except SQLAlchemyError as error:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=error)
  chain[index] = _Year(saved, period)
  return OperationOutcome(ok=True, data=_view(chain, index), created=existing is None)


async def _input_refusal(session: AsyncSession, company_id: UUID, input_: Mapping[str, Any], period: Mapping[str, Any]) -> OperationOutcome | None:
  change = input_.get("ownership_change")
  if change and not period["period_start"] <= change["date"] <= period["period_end"]:
    return _refused("LOSS_CARRYFORWARD_CHANGE_OUTSIDE_YEAR", field="ownership_change.date")
  last_year = _group_block_last_year(change, period)
  if last_year is not None and last_year < int(period["period_end"][:4]):
    return _refused("LOSS_CARRYFORWARD_BLOCK_END_BEFORE_CHANGE", field="ownership_change.group_block_last_year")
  stated = to_double(input_.get("amount_block_reduction") or 0) + to_double(input_.get("group_block_reduction") or 0)
  if round_ore(stated) > round_ore(input_["brought_forward"]):
    return _refused("LOSS_CARRYFORWARD_REDUCTIONS_EXCEED", field="amount_block_reduction")
  document_id, notice_id = input_.get("document_id"), input_.get("tax_assessment_notice_id")
  if document_id and not await register.has_document(session, company_id, UUID(document_id)):
    return _refused("LOSS_CARRYFORWARD_LINK_NOT_FOUND", field="document_id")
  if notice_id and not await register.has_tax_assessment_notice(session, company_id, UUID(notice_id)):
    return _refused("LOSS_CARRYFORWARD_LINK_NOT_FOUND", field="tax_assessment_notice_id")
  return None


def _group_block_last_year(change: Mapping[str, Any] | None, period: Mapping[str, Any]) -> int | None:
  if not change or not change["group_block"]:
    return None
  stated = change.get("group_block_last_year")
  return default_group_block_last_year(int(period["period_end"][:4])) if stated is None else stated


def _draft_row(input_: Mapping[str, Any], period: Mapping[str, Any], id_: str | None) -> dict[str, Any]:
  """The row as the input states it: a computed reduction still 0 and the deficit carried forward None."""
  change = input_.get("ownership_change")
  amount_block = change if change and change["amount_block"] else None
  stated_b, stated_c = input_.get("amount_block_reduction"), input_.get("group_block_reduction")
  return {
    "id": id_,
    "fiscal_period_id": period["id"],
    "brought_forward": round_ore(input_["brought_forward"]),
    "result_before_deficit": _ore_or_none(input_.get("result_before_deficit")),
    "group_contributions_received": round_ore(input_.get("group_contributions_received") or 0),
    "amount_block_reduction": round_ore(stated_b or 0),
    "amount_block_manual": stated_b is not None,
    "group_block_reduction": round_ore(stated_c or 0),
    "group_block_manual": stated_c is not None,
    "carried_forward": None,
    "ownership_change_date": change["date"] if change else None,
    "ownership_change_source": "manual" if change else None,
    "amount_block_applies": amount_block is not None,
    "acquisition_cost": _ore_or_none(amount_block.get("acquisition_cost")) if amount_block else None,
    "capital_contributions": round_ore(amount_block.get("capital_contributions") or 0) if amount_block else Decimal(0),
    "group_block_applies": bool(change and change["group_block"]),
    "group_block_last_year": _group_block_last_year(change, period),
    "source": input_["source"],
    "note": js_trim(input_.get("note") or "") or None,
    "document_id": input_.get("document_id"),
    "tax_assessment_notice_id": input_.get("tax_assessment_notice_id"),
    "updated_at": None,
  }


def _column_types(row: Mapping[str, Any]) -> dict[str, Any]:
  """The draft's text dates and ids as the columns take them."""
  changed = row["ownership_change_date"]
  links = {name: UUID(row[name]) if row[name] else None for name in ("document_id", "tax_assessment_notice_id")}
  return {**row, **links, "ownership_change_date": date.fromisoformat(changed) if changed else None}


def _ore_or_none(value: Any) -> Decimal | None:
  return None if value is None else round_ore(value)


def _deductible(brought_forward: Decimal, amount_block_reduction: Decimal, group_block_reduction: Decimal) -> Decimal:
  return round_ore(max(Decimal(0), brought_forward - amount_block_reduction - group_block_reduction))


async def load_register_deficit(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any] | None:
  """loadRegisterDeficit: the register's row for a fiscal year, None when the year has none. `deductible` is what the year deducts:
  4.14 a (broughtForward) less the spärrar on 4.14 b (amountBlockReduction) and 4.14 c (groupBlockReduction)."""
  row = await repository.loss_carryforward_of_period(session, company_id, UUID(str(fiscal_period_id)))
  if row is None:
    return None
  return {
    "taxLossCarryforwardId": str(row.id),
    "broughtForward": row.brought_forward,
    "amountBlockReduction": row.amount_block_reduction,
    "groupBlockReduction": row.group_block_reduction,
    "deductible": _deductible(row.brought_forward, row.amount_block_reduction, row.group_block_reduction),
    "source": str(row.source),
  }
