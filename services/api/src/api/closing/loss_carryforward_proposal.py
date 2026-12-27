"""What the app already knows about a fiscal year's deficit, offered when the user opens a year in the underskottsregister
(src/lib/bokslut/loss-carryforward/proposal.ts). Nothing is written here: the user picks a figure (or types one) and saves it.

The previous fiscal year is the one ending the day before this one starts: a deficit from a year across a gap is not last year's.

  computed: the previous fiscal year in the register carries a deficit forward (the roll-forward).
  ink2_history: the previous fiscal year's INK2 as this app computes it from its books (INK2S 4.16, the underskott carried to the
    next year).
  tax_assessment: a slutskattebesked registered for the previous fiscal year. tax_assessment_notices holds no amounts, so it is
    offered as the document to read the fastställt underskott from and to link, not as a figure.

The year's own result before the deduction is offered from this year's INK2 (4.15 or 4.16 with 4.14 a added back)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.closing import loss_carryforward_repository as register
from api.closing.loss_carryforward import list_loss_carryforwards, load_fiscal_period, register_gate


@dataclass(frozen=True, slots=True)
class _Ink2Figures:
  deficit: Decimal
  result_before_deficit: Decimal


async def propose_loss_carryforward(ctx: OperationContext, fiscal_period_id: str) -> OperationOutcome:
  """{fiscal_period, previous_fiscal_period, existing, candidates, result_before_deficit}: `existing` the year as the register
  holds it, `candidates` {source, amount, fiscal_period_id, fiscal_period_name} (a tax_assessment one with
  tax_assessment_notice_id, decision_date and no amount), `result_before_deficit` None when it cannot be computed."""
  if refusal := await register_gate(ctx.session, ctx.company_id):
    return refusal
  period = await load_fiscal_period(ctx.session, ctx.company_id, fiscal_period_id)
  if period is None:
    return OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND", details={"fiscal_period_id": fiscal_period_id})
  found = await resolve_previous_fiscal_period(ctx.session, ctx.company_id, period)
  previous = {name: found[name] for name in period} if found else None

  listed = await list_loss_carryforwards(ctx)
  if not listed.ok:
    return listed
  years = listed.data["tax_loss_carryforwards"]
  candidates = await _candidates(ctx, previous, _year_of(years, previous)) if previous else []
  own = await _ink2_figures(ctx, period["id"])
  return OperationOutcome(
    ok=True,
    data={
      "fiscal_period": period,
      "previous_fiscal_period": previous,
      "existing": _year_of(years, period),
      "candidates": candidates,
      "result_before_deficit": own.result_before_deficit if own else None,
    },
  )


def _year_of(years: Iterable[dict[str, Any]], period: Mapping[str, Any]) -> dict[str, Any] | None:
  return next((year for year in years if year["fiscal_period_id"] == period["id"]), None)


async def _candidates(ctx: OperationContext, previous: Mapping[str, Any], in_register: Mapping[str, Any] | None) -> list[dict[str, Any]]:
  def candidate(source: str, amount: Decimal | None, **link: str) -> dict[str, Any]:
    return {"source": source, "amount": amount, "fiscal_period_id": previous["id"], "fiscal_period_name": previous["name"], **link}

  candidates = []
  if in_register and in_register["carried_forward"] is not None:
    candidates.append(candidate("computed", in_register["carried_forward"]))
  if ink2 := await _ink2_figures(ctx, previous["id"]):
    candidates.append(candidate("ink2_history", ink2.deficit))
  if notice := await register.latest_tax_assessment_notice(ctx.session, ctx.company_id, UUID(previous["id"])):
    candidates.append(candidate("tax_assessment", None, tax_assessment_notice_id=notice["id"], decision_date=notice["decision_date"]))
  return candidates


async def _ink2_figures(ctx: OperationContext, fiscal_period_id: str) -> _Ink2Figures | None:
  """INK2S figures of a year, or None when the engine cannot produce them (logged)."""
  # The engine reads closing's services, which import this module.
  from api.tax.ink2 import engine

  try:
    async with ctx.session.begin_nested():
      ink2s = (await engine.generate_ink2_declaration(ctx.session, ctx.company_id, fiscal_period_id))["ink2s"]
  except Exception as error:
    ctx.log.warn("loss-carryforward: INK2 figures unavailable", {"fiscalPeriodId": fiscal_period_id, "error": str(error)})
    return None
  return _Ink2Figures(deficit=ink2s["7770"], result_before_deficit=ink2s["7670"] - ink2s["7770"] + ink2s["7763"])
