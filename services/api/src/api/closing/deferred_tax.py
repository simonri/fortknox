"""Uppskjuten skatt for one K3 fiscal year (BFNAR 2012:1 kap. 29, src/lib/bokslut/tax-provision/deferred-tax-service.ts): the
user's inputs, the proposal the year-end wizard shows, the posting, and the year's movements. The arithmetic is in
deferred_tax_rules.py.

The temporary differences:
  - a tax loss carried forward (the year's closing underskott from the bolagsskatt computation), only when the user has judged it
    recoverable and said why (29.29: convincing factors after losses);
  - differences entered by hand (an item whose book and tax values differ that the register does not compute);
  - buildings and markanläggningar with a tax plan: their carrying amount against their tax value on that plan (IL 19-20 kap.,
    asset_building_tax.py).

K3 years only: a K2 company books no deferred tax (K2 has no kap. 29), so a K2 year gets no proposal and the posting refuses one."""

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal
from typing import Annotated, Any, Literal, NamedTuple, get_args
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping.link_stamp import link_basis_columns
from api.closing import deferred_tax_repository as repository
from api.closing.asset_building_tax import load_building_temporary_differences
from api.closing.deferred_tax_rules import (
  DEFERRED_TAX_ASSET_ACCOUNT,
  DEFERRED_TAX_LIABILITY_ACCOUNT,
  DeferredTaxBalances,
  DeferredTaxKind,
  TemporaryDifferenceInput,
  closing_deferred_tax,
  deferred_tax_item,
  deferred_tax_posting,
  loss_carryforward_difference,
)
from api.closing.dispositions_business_event import year_end_disposition_business_event
from api.closing.rows import uuid_or_none
from api.common.js_json import js_number
from api.common.refusal import coded_refusal
from api.common.zod import RefineCtx, ZBool, ZMoney, ZodModel, ZString, gte, js_trim, lte, max_len, min_len, safe_parse, trim, zod_output, zod_refine
from api.companies.accounting_framework import resolve_accounting_framework
from api.money import from_double, round_ore, to_double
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


@contextmanager
def _failing_as(what: str) -> Iterator[None]:
  try:
    yield
  except SQLAlchemyError as error:
    raise RuntimeError(f"{what}: {error}") from error


def _empty_assessment() -> dict[str, Any]:
  return {"loss_recognised": False, "loss_reason": None, "manual_items": []}


async def _load_period(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any] | None:
  period_id = uuid_or_none(fiscal_period_id)
  with _failing_as("Kunde inte läsa räkenskapsåret"):
    return await repository.fiscal_period(session, company_id, period_id) if period_id else None


async def _saved_assessment(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any] | None:
  """The year's inputs, None when the user has not saved any."""
  with _failing_as("Kunde inte läsa underlaget för uppskjuten skatt"):
    row = await repository.assessment(session, company_id, UUID(fiscal_period_id))
  if row is None:
    return None
  manual = safe_parse(list[ManualDifferenceSchema], row["manual_items"])
  return {**row, "manual_items": zod_output(manual.data) if manual.success else []}


async def load_deferred_tax_assessment(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """The year's inputs {loss_recognised, loss_reason, manual_items}: no loss recognised and no differences until saved."""
  return await _saved_assessment(session, company_id, fiscal_period_id) or _empty_assessment()


async def save_deferred_tax_assessment(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str, input_: Mapping[str, Any], *, dry_run: bool = False
) -> dict[str, Any]:
  """Save the year's inputs, a parsed DeferredTaxAssessmentSchema; answers them as saved. `dry_run`: the same checks, and the
  inputs as they would be saved. Refuses a locked or closed year, and a K2 year (DeferredTaxNotApplicableError)."""
  period = await _load_period(session, company_id, fiscal_period_id)
  if period is None:
    raise coded_refusal("PERIOD_NOT_FOUND", "Fiscal period not found")
  if period["is_closed"] or period["locked_at"] or period["closing_entry_id"]:
    raise coded_refusal("PERIOD_LOCKED", "The fiscal period is locked or closed")
  if await resolve_accounting_framework(session, company_id, fiscal_period_id) != "k3":
    raise DeferredTaxNotApplicableError
  stated = {
    "loss_recognised": input_["loss_recognised"],
    "loss_reason": js_trim(input_.get("loss_reason") or "") or None,
    "manual_items": input_["manual_items"],
  }
  if dry_run:
    return stated
  with _failing_as("Kunde inte spara underlaget för uppskjuten skatt"):
    await repository.save_assessment(session, company_id, user_id, UUID(fiscal_period_id), stated)
  return await load_deferred_tax_assessment(session, company_id, fiscal_period_id)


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


async def build_deferred_tax_proposal(
  session: AsyncSession, company_id: UUID, fiscal_period_id: str, options: Mapping[str, Any]
) -> dict[str, Any] | None:
  """The deferred tax disposition of the year (options: closingDeficit), `{proposal, snapshot}`, or None in a K2 year. The
  snapshot {rate, closingDeficit, assessment, items, opening, closing, change, needsInputs} is there even when nothing changes and
  the proposal is None, so the wizard can show the items.

  The closing deferred tax is what the year's inputs state; the change is measured against what the ledger holds. needsInputs: the
  ledger holds deferred tax (2240/1370) and nobody has saved the year's inputs. Nothing is proposed then, and nothing can be posted
  from any door: the items are only what the app can see (the buildings, the year's underskott), so a posting would take every other
  difference behind that balance (an SIE import, a voucher booked by hand, last year's loss) back through 8940 unasked."""
  if await resolve_accounting_framework(session, company_id, fiscal_period_id) != "k3":
    return None
  saved = await _saved_assessment(session, company_id, fiscal_period_id)
  assessment = saved or _empty_assessment()
  _, held = await deferred_tax_balances(session, company_id, fiscal_period_id)
  period = await _load_period(session, company_id, fiscal_period_id)
  buildings = await load_building_temporary_differences(session, company_id, period) if period else []
  closing_deficit = round_ore(max(Decimal(0), options["closingDeficit"]))
  items = deferred_tax_items(
    assessment,
    closing_deficit,
    computed=[TemporaryDifferenceInput("building", building.name, "asset", building.carrying_amount, building.tax_value) for building in buildings],
  )
  posting = deferred_tax_posting(held, closing_deferred_tax(items))
  figures = {"rate": from_double(BOLAGSSKATT_RATE), "opening": posting.opening, "closing": posting.closing, "change": posting.change}
  ledger_holds = abs(held.liability) >= _HALF_ORE or abs(held.asset) >= _HALF_ORE
  snapshot = {
    **figures,
    "closingDeficit": closing_deficit,
    "assessment": assessment,
    "items": items,
    "needsInputs": saved is None and ledger_holds,
  }
  if snapshot["needsInputs"] or not posting.lines:
    return {"proposal": None, "snapshot": snapshot}
  amount = abs(posting.change)
  effect = ("ökar", "kostnad") if posting.change >= 0 else ("minskar", "intäkt")
  proposal = {
    "kind": "uppskjuten_skatt_kap29",
    "label": "Uppskjuten skatt",
    "description": f"Uppskjuten skatt {effect[0]} med {js_number(to_double(amount))} kr (K3 kap. 29): "
    + f"{effect[1]} på 8940 mot uppskjuten skatt i balansräkningen.",
    "amount": amount,
    "signedAmount": posting.change,
    "lines": posting.lines,
    "warnings": [],
    "computation": {**figures, "items": items},
  }
  return {"proposal": proposal, "snapshot": snapshot}


async def post_deferred_tax(
  session: AsyncSession, company_id: UUID, user_id: UUID, period: Mapping[str, Any], options: Mapping[str, Any]
) -> engine.Entry | None:
  """Post the year's deferred tax (options: closingDeficit): a year_end voucher on 8940/2240/1370 and the items it was computed
  from, in one transaction (commit_deferred_tax). None when there is nothing to post."""
  built = await build_deferred_tax_proposal(session, company_id, period["id"], options)
  if built is None:
    raise DeferredTaxNotApplicableError
  proposal, snapshot = built["proposal"], built["snapshot"]
  if proposal is None:
    return None
  draft = await posting_port.draft_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: year_end_disposition_business_event(
      disposition="uppskjuten_skatt_kap29",
      fiscal_period_id=period["id"],
      period_end=period["period_end"],
      amount=proposal["amount"],
      link_basis=link_basis_columns("user_created"),
    ),
    input_={
      "fiscal_period_id": period["id"],
      "entry_date": period["period_end"],
      "description": f"Bokslutsdisposition: {proposal['label']}",
      "source_type": "year_end",
      "lines": proposal["lines"],
    },
  )
  posting = {name: snapshot[name] for name in ("closing", "change", "items")}
  committed = await posting_port.commit_sql_posting(session, company_id, user_id, fn="commit_deferred_tax", args=[draft, posting])
  return committed["entry"]


async def deferred_tax_movements(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """The year's movements in deferred tax (ÅRL 5:36 for större företag, K3 29.34-29.35): `liability` and `asset` {opening, change,
  closing} on 2240 and 1370 from the ledger, and `byKind` [{kind, opening, closing}] from the posted items of this year and of the
  latest earlier year."""
  opening, closing = await deferred_tax_balances(session, company_id, fiscal_period_id)
  period = await _load_period(session, company_id, fiscal_period_id)
  with _failing_as("Kunde inte läsa posterna för uppskjuten skatt"):
    posted = await repository.posted_items(session, company_id)
  period_start = period["period_start"] if period else ""
  this_year = [item for item in posted if item["fiscal_period_id"] == fiscal_period_id]
  latest_earlier = max((item["period_end"] for item in posted if item["period_end"] < period_start), default=None)
  earlier = [item for item in posted if item["period_end"] == latest_earlier]

  def total(items: list[dict[str, Any]], kind: str) -> Decimal:
    return round_ore(sum((item["deferred_tax"] for item in items if item["kind"] == kind), Decimal(0)))

  def movement(start: Decimal, end: Decimal) -> dict[str, Decimal]:
    return DeferredTaxMovement(start, round_ore(end - start), end)._asdict()

  # A year with nothing posted keeps the latest earlier year's items.
  by_kind = [
    {"kind": kind, "opening": total(earlier, kind), "closing": total(this_year or earlier, kind)} for kind in get_args(DeferredTaxKind.__value__)
  ]
  return {
    "liability": movement(opening.liability, closing.liability),
    "asset": movement(opening.asset, closing.asset),
    "byKind": [row for row in by_kind if row["opening"] or row["closing"]],
  }
