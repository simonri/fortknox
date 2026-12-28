"""The guided transition to K3 (BFNAR 2012:1 kap. 35) for a company whose earlier årsredovisningar were prepared under K2
(src/lib/bokslut/k3-transition/transition-service.ts): start it on the first K3 year, split the fixed assets on components at the
transition date (35.18, asset_transition_split.py), choose the relief rules (35.21-35.29, 35.34) and describe the changed
principles (35.33), then commit: one voucher in that year, dated its first day, with the opening deferred tax (unless 35.27) and
the stated adjustments against equity (35.11). Locked and closed years are never touched. The facts are what the
årsredovisning's transition notes read (35.30-35.33). A refusal is a K3TransitionBlockedError or K3TransitionInvalidError
(api.bookkeeping.service)."""

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, NoReturn
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port, posting_rpc
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.service import K3TransitionBlockedError, K3TransitionInvalidError, k3_transition_block_from_rpc
from api.bookkeeping.year_end_business_events import posting_evidence
from api.closing import k3_transition_repository as repository
from api.closing.asset_building_tax import load_building_temporary_differences
from api.closing.asset_service import list_assets
from api.closing.asset_tax_plan import is_tax_real_property, tax_plan_for_year
from api.closing.asset_transition_split import list_transition_split_candidates
from api.closing.deferred_tax import ManualDifferenceSchema, deferred_tax_balances, deferred_tax_items
from api.closing.deferred_tax_rules import DeferredTaxPosting, TemporaryDifferenceInput, closing_deferred_tax, deferred_tax_posting
from api.closing.k3_transition_rules import K3_RELIEF_RULE_CODES, TRANSITION_DESCRIPTION, adjustment_errors, transition_lines
from api.closing.plan_calendar import add_days_iso
from api.common.api_schemas._shared import one_of
from api.common.invariants.zod import AccountNumberSchema
from api.common.refusal import coded_refusal
from api.common.zod import OMIT, ZBool, ZMoney, ZodModel, ZString, gte, js_trim, lte, max_len, min_len, trim, uuid, zod_output
from api.companies.accounting_framework import get_fiscal_period_framework, is_reliable_framework_source, resolve_accounting_framework
from api.companies.entity_type import resolve_company_entity_type, retained_result_account
from api.models.bookkeeping import JournalEntryStatus
from api.money import from_double, round_ore
from api.tax.ink2.corporate_tax import BOLAGSSKATT_RATE

_ZERO = Decimal(0)

type _ReliefRule = Annotated[str, one_of(K3_RELIEF_RULE_CODES, 'Invalid option: expected one of "' + '"|"'.join(K3_RELIEF_RULE_CODES) + '"', "invalid_value")]


class StartK3TransitionSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  fiscal_period_id: Annotated[ZString, uuid()]


class UpdateK3TransitionSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  deferred_tax_relief: ZBool = OMIT
  relief_rules: Annotated[list[_ReliefRule], max_len(len(K3_RELIEF_RULE_CODES))] = OMIT
  changed_principles: Annotated[ZString, max_len(4000)] = OMIT


class TransitionAdjustmentSchema(ZodModel):
  """An adjustment of the opening balance: a balance sheet account, + debit / - credit."""

  model_config = ConfigDict(extra="forbid")

  account_number: AccountNumberSchema
  amount: Annotated[ZMoney, gte(-1_000_000_000_000), lte(1_000_000_000_000)]
  description: Annotated[ZString, trim(), min_len(1), max_len(200)]


class LossCarryforwardSchema(ZodModel):
  """A tax loss carried into the first K3 year, recognised only with the 29.29 judgement."""

  model_config = ConfigDict(extra="forbid")

  deficit: Annotated[ZMoney, gte(0), lte(1_000_000_000_000)]
  reason: Annotated[ZString, trim(), min_len(1), max_len(2000)]


class K3TransitionPostingSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  adjustments: Annotated[list[TransitionAdjustmentSchema], max_len(50)] = []
  loss_carryforward: LossCarryforwardSchema | None = None
  manual_items: Annotated[list[ManualDifferenceSchema], max_len(100)] = []


def k3_transition_posting_input(body: K3TransitionPostingSchema) -> dict[str, Any]:
  """The parsed K3TransitionPostingSchema with every key, loss_carryforward's null default included."""
  return {"loss_carryforward": None, **zod_output(body)}


async def _load(session: AsyncSession, company_id: UUID) -> tuple[dict[str, Any], bool] | None:
  """The transition and whether it is committed: its voucher is posted, or it was committed with nothing to book."""
  try:
    found = await repository.k3_transition(session, company_id)
  except SQLAlchemyError as error:
    raise RuntimeError(f"Kunde inte läsa övergången till K3: {error}") from error
  if found is None:
    return None
  row, entry_status = found
  committed = bool(row["committed_at"]) and (not row["journal_entry_id"] or entry_status == JournalEntryStatus.POSTED)
  return row, committed


async def _load_period(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any] | None:
  try:
    return await repository.transition_period(session, company_id, fiscal_period_id)
  except SQLAlchemyError as error:
    raise RuntimeError(f"Kunde inte läsa räkenskapsåret: {error}") from error


def _is_open(period: Mapping[str, Any]) -> bool:
  return not period["is_closed"] and not period["locked_at"]


async def get_k3_transition(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The transition as it stands: {transition, committed, period, assets}. `period` is the first K3 year, whose first day is the
  transition date (35.7); `assets` the register's tangible assets from before it (35.18). All empty when it is not started."""
  loaded = await _load(session, company_id)
  if loaded is None:
    return {"transition": None, "committed": False, "period": None, "assets": []}
  row, committed = loaded
  period = await _load_period(session, company_id, row["fiscal_period_id"])
  assets = await list_transition_split_candidates(session, company_id, period["period_start"]) if period else []
  return {"transition": row, "committed": committed, "period": period, "assets": assets}


async def k3_transition_year(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any] | None:
  """A fiscal year as the transition sees it: its framework, where that comes from and whether it is a choice made for the year
  (a company default is not: which framework applies is then still the owner's to decide), and whether the year is open."""
  period = await _load_period(session, company_id, fiscal_period_id)
  if period is None:
    return None
  year = await get_fiscal_period_framework(session, company_id, period["id"])
  return {
    "fiscal_period_id": period["id"],
    "framework": year.framework,
    "framework_source": year.source,
    "framework_confirmed": is_reliable_framework_source(year.source),
    "open": _is_open(period),
  }


async def _require_open_k3_year(session: AsyncSession, company_id: UUID, period: Mapping[str, Any]) -> None:
  if not _is_open(period):
    raise K3TransitionBlockedError("period_locked")
  if await resolve_accounting_framework(session, company_id, period["id"]) != "k3":
    raise K3TransitionBlockedError("not_k3")


async def check_start_k3_transition(session: AsyncSession, company_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  """The checks a start must pass, writing nothing: what a dry run answers, {fiscal_period_id, fiscal_period_name,
  transition_date}."""
  period = await _load_period(session, company_id, input_["fiscal_period_id"])
  if period is None:
    raise coded_refusal("PERIOD_NOT_FOUND", "Fiscal period not found")
  await _require_open_k3_year(session, company_id, period)
  if await _load(session, company_id):
    raise K3TransitionBlockedError("already_started")
  return {"fiscal_period_id": period["id"], "fiscal_period_name": period["name"], "transition_date": period["period_start"]}


async def start_k3_transition(session: AsyncSession, company_id: UUID, user_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Start the transition on the first K3 year (an open year reported under K3); answers get_k3_transition."""
  plan = await check_start_k3_transition(session, company_id, input_)
  try:
    await repository.insert_k3_transition(session, company_id, user_id, plan["fiscal_period_id"])
  except RpcError as error:
    if error.code == "23505":
      raise K3TransitionBlockedError("already_started") from None
    raise RuntimeError(f"Kunde inte påbörja övergången till K3: {error.message}") from error
  return await get_k3_transition(session, company_id)


async def check_update_k3_transition(session: AsyncSession, company_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  """The change an update makes, checked, writing nothing: what a dry run answers, {k3_transition_id, next}. `next` holds the
  35.27 choice and the note facts (35.31, 35.33) as they will read, unchanged ones as they are."""
  row, committed = await _require_started(session, company_id)
  relief = input_.get("deferred_tax_relief", row["deferred_tax_relief"])
  # What was booked stays as booked; the note facts stay editable.
  if relief != row["deferred_tax_relief"] and committed:
    raise K3TransitionBlockedError("committed")
  return {
    "k3_transition_id": row["id"],
    "next": {
      "deferred_tax_relief": relief,
      "relief_rules": sorted(set(input_["relief_rules"])) if "relief_rules" in input_ else row["relief_rules"],
      "changed_principles": js_trim(input_["changed_principles"]) if "changed_principles" in input_ else row["changed_principles"],
    },
  }


async def update_k3_transition(session: AsyncSession, company_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Save the 35.27 choice and the note facts; answers get_k3_transition."""
  change = await check_update_k3_transition(session, company_id, input_)
  try:
    # Every field written, unchanged ones as they are: the guard compares values, so an unchanged relief passes on a committed
    # transition.
    await repository.update_k3_transition(session, company_id, change["k3_transition_id"], change["next"])
  except RpcError as error:
    _refuse(error, "Kunde inte spara övergången till K3")
  return await get_k3_transition(session, company_id)


async def check_delete_k3_transition(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """Whether the transition can be dropped (not committed, no splits left), writing nothing: {k3_transition_id}."""
  row, committed = await _require_started(session, company_id)
  if committed:
    raise K3TransitionBlockedError("committed")
  try:
    splits = await repository.transition_split_count(session, company_id, row["id"])
  except SQLAlchemyError as error:
    raise RuntimeError(f"Kunde inte läsa komponentuppdelningarna: {error}") from error
  if splits:
    raise K3TransitionBlockedError("has_splits")
  return {"k3_transition_id": row["id"]}


async def delete_k3_transition(session: AsyncSession, company_id: UUID) -> None:
  """Drop a transition that is not committed and has no splits left."""
  plan = await check_delete_k3_transition(session, company_id)
  try:
    await repository.delete_k3_transition(session, company_id, plan["k3_transition_id"])
  except RpcError as error:
    _refuse(error, "Kunde inte ta bort övergången till K3")


async def _require_started(session: AsyncSession, company_id: UUID) -> tuple[dict[str, Any], bool]:
  loaded = await _load(session, company_id)
  if loaded is None:
    raise K3TransitionBlockedError("not_started")
  return loaded


def _refuse(error: RpcError, fallback: str) -> NoReturn:
  if error.code == "PT409" and (reason := k3_transition_block_from_rpc(error.message)):
    raise K3TransitionBlockedError(reason) from None
  raise RuntimeError(f"{fallback}: {error.message}") from error


async def preview_k3_transition(session: AsyncSession, company_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  """The transition voucher as it would be posted, writing nothing: {transition_date, equity_account, deferred_tax, lines,
  warnings}. `deferred_tax` is {relief, rate, items, held, opening, change}: `held` what the ledger holds on 2240 less 1370 at
  the transition (0 under 35.27, where it is not read), `opening` the opening deferred tax. `input_` is
  k3_transition_posting_input's."""
  row, period = await _open_context(session, company_id)
  return await _preview(session, company_id, row, period, input_)


async def _open_context(session: AsyncSession, company_id: UUID) -> tuple[dict[str, Any], dict[str, Any]]:
  """The transition and its year, while it can still be booked."""
  row, committed = await _require_started(session, company_id)
  if committed:
    raise K3TransitionBlockedError("committed")
  period = await _load_period(session, company_id, row["fiscal_period_id"])
  if period is None:
    raise K3TransitionBlockedError("not_started")
  # The year may have been switched back to K2 since the transition began.
  await _require_open_k3_year(session, company_id, period)
  return row, period


async def _preview(session: AsyncSession, company_id: UUID, row: Mapping[str, Any], period: Mapping[str, Any], input_: Mapping[str, Any]) -> dict[str, Any]:
  if errors := adjustment_errors(input_["adjustments"]):
    raise K3TransitionInvalidError(" ".join(errors))
  equity_account = retained_result_account(await resolve_company_entity_type(session, company_id))
  relief = row["deferred_tax_relief"]
  # Under 35.27 nothing about deferred tax is booked, so neither the differences nor the ledger's balance are read.
  items: list[dict[str, Any]] = []
  warnings: list[str] = []
  posting = DeferredTaxPosting(_ZERO, _ZERO, _ZERO, [])
  if not relief:
    items = await _opening_differences(session, company_id, period, input_)
    warnings = await _buildings_without_tax_plan(session, company_id, period["period_start"])
    held, _ = await deferred_tax_balances(session, company_id, period["id"])
    posting = deferred_tax_posting(held, closing_deferred_tax(items))

  candidates = await list_transition_split_candidates(session, company_id, period["period_start"])
  if unsplit := sum(candidate["status"] in ("plain", "later_depreciation_posted") for candidate in candidates):
    warnings.append(
      f"{unsplit} materiella anläggningstillgångar har en plan för hela tillgången. Dela upp dem som har betydande komponenter "
      + "med väsentligt olika nyttjandeperioder (K3 punkt 17.4 och 35.18)."
    )
  return {
    "transition_date": period["period_start"],
    "equity_account": equity_account,
    "deferred_tax": {
      "relief": relief,
      "rate": from_double(BOLAGSSKATT_RATE),
      "items": items,
      "held": posting.opening,
      "opening": posting.closing,
      "change": posting.change,
    },
    "lines": transition_lines(equity_account=equity_account, adjustments=input_["adjustments"], deferred_tax_lines=posting.lines),
    "warnings": warnings,
  }


async def _opening_differences(session: AsyncSession, company_id: UUID, period: Mapping[str, Any], input_: Mapping[str, Any]) -> list[dict[str, Any]]:
  """The temporary differences at the transition date, the day before the first K3 year, with the tax plans that reach that
  year."""
  day_before = add_days_iso(period["period_start"], -1)
  buildings = await load_building_temporary_differences(
    session, company_id, {"id": period["id"], "period_start": day_before, "period_end": day_before}, year_start=period["period_start"]
  )
  loss = input_["loss_carryforward"]
  return deferred_tax_items(
    {"loss_recognised": loss is not None, "loss_reason": loss["reason"] if loss else None, "manual_items": input_["manual_items"]},
    loss["deficit"] if loss else _ZERO,
    computed=[TemporaryDifferenceInput("building", building.name, "asset", building.carrying_amount, building.tax_value) for building in buildings],
  )


async def _buildings_without_tax_plan(session: AsyncSession, company_id: UUID, transition_date: str) -> list[str]:
  return [
    f"{asset['name']} har ingen skattemässig avskrivningsplan, så ingen uppskjuten skatt beräknas för den. "
    + "Ange planen på tillgången eller som en egen temporär skillnad."
    for asset in await list_assets(session, company_id)
    if is_tax_real_property(asset)
    and asset["category"] != "land"
    and asset["acquisition_date"] < transition_date
    and not (asset["disposed_at"] and asset["disposed_at"] < transition_date)
    and tax_plan_for_year(asset, transition_date) is None
  ]


def k3_transition_business_event(*, fiscal_period_id: str, transition_date: str, amount: Decimal) -> BusinessEventDraft:
  """The business event of the transition voucher, for the posting port."""
  evidence = posting_evidence(link_basis_columns("user_created"))
  return {
    "kind": "ledger.k3_transition",
    "category": None,
    "occurredOn": transition_date,
    "subject": {"type": "fiscal_period", "id": fiscal_period_id},
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "evidence": evidence["evidence"],
    "pendingOperationId": evidence["pendingOperationId"],
    "mappingVersion": mapping_version("k3Transition"),
    "jurisdiction": "SE",
  }


async def commit_k3_transition_posting(session: AsyncSession, company_id: UUID, user_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Commit the transition: the voucher (when there is anything to book) and the transition marked committed, in one transaction
  (commit_k3_transition). Answers {entry, preview}, the entry None when there was nothing to book."""
  row, period = await _open_context(session, company_id)
  preview = await _preview(session, company_id, row, period, input_)
  tax = preview["deferred_tax"]
  if not preview["lines"]:
    try:
      await posting_rpc.commit_k3_transition(session, company_id, None, preview["equity_account"], tax["opening"], tax["change"], tax["items"])
    except RpcError as error:
      if error.code == "23514" and re.search("locked|closed", error.message, re.IGNORECASE):
        raise K3TransitionBlockedError("period_locked") from None
      _refuse(error, "Kunde inte bokföra övergången till K3")
    return {"entry": None, "preview": preview}

  amount = round_ore(sum((line["debit_amount"] for line in preview["lines"]), _ZERO))
  draft = await posting_port.draft_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: k3_transition_business_event(fiscal_period_id=period["id"], transition_date=period["period_start"], amount=amount),
    input_={
      "fiscal_period_id": period["id"],
      "entry_date": period["period_start"],
      "description": TRANSITION_DESCRIPTION,
      "source_type": "system",
      "voucher_series": "A",
      "lines": preview["lines"],
    },
  )
  register = {
    "equityAccount": preview["equity_account"],
    "openingDeferredTax": tax["opening"],
    "deferredTaxChange": tax["change"],
    "items": tax["items"],
  }
  committed = await posting_port.commit_sql_posting(session, company_id, user_id, fn="commit_k3_transition", args=[draft, register])
  return {"entry": committed["entry"], "preview": preview}
