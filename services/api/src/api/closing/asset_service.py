"""The asset register's reads and writes, and the disposal of an asset (the database half of
src/lib/bokslut/assets/asset-service.ts; its rules are asset_register, the disposal's figures asset_disposal).

An asset is its row as api.closing.repository reads it, with its component register (`components`) and its posted value
adjustments (`value_adjustments`, with the voucher's status so a storno takes one out)."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.assets import service as asset_rpc
from api.assets.repository import posted_depreciation_asset_ids
from api.bookkeeping import engine, posting_port
from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import SINGLE_ROW_MESSAGE, pg_error_code, pg_error_message
from api.bookkeeping.settlement_account import resolve_primary_bank_account
from api.closing import repository
from api.closing.asset_chart_accounts import chart_aware_default_accounts, ensure_asset_accounts_in_chart
from api.closing.asset_component_history import load_component_splits
from api.closing.asset_disposal import AssetAlreadyDisposedError, asset_disposal_business_event, build_asset_disposal_plan
from api.closing.asset_k3_components import amount_of
from api.closing.asset_opening_depreciation import AssetOpeningDepreciationInvalidError, validate_opening_depreciation
from api.closing.asset_register import (
  BAS_RANGES_BY_CATEGORY,
  DEFAULT_ACCOUNTS_BY_CATEGORY,
  OWN_DEVELOPMENT_ACCOUNTS,
  AssetComponentsInvalidError,
  AssetCorrectionBlockedError,
  AssetDeleteBlockedError,
  AssetLandInvalidError,
  AssetNotFoundError,
  AssetOwnDevelopmentAccountError,
  AssetOwnDevelopmentRefusedError,
  AssetReachedBooks,
  ComponentPatchPlan,
  asset_delete_block_reason,
  component_columns,
  in_bas_range,
  is_own_development_account,
  land_row_valid,
  opening_columns,
  plan_component_patch,
  resolve_component_openings,
)
from api.closing.asset_write_downs import effective_adjustments
from api.closing.component_depreciation import active_components_of, has_components
from api.common.js_json import js_number
from api.companies.accounting_framework import framework_on_date
from api.money import round_ore, to_double

log = structlog.get_logger("bokslut/asset-service")

_ACCOUNT_COLUMNS = {"asset": "bas_asset_account", "accumulated": "bas_accumulated_account", "expense": "bas_expense_account"}


@contextmanager
def _failing_as(message: str) -> Iterator[None]:
  """A failed read or write as the TS reported it: the message, then the database's own."""
  try:
    yield
  except DBAPIError as error:
    raise RuntimeError(f"{message}: {pg_error_message(error)}") from error
  except (SQLAlchemyError, ValueError) as error:
    raise RuntimeError(f"{message}: {error}") from error


# ── Reads ────────────────────────────────────────────────────────


async def list_assets(session: AsyncSession, company_id: UUID, *, active_only: bool = False) -> list[dict[str, Any]]:
  """The company's assets by acquisition date."""
  return await repository.asset_rows(session, company_id, active_only=active_only)


async def get_asset(session: AsyncSession, company_id: UUID, asset_id: str) -> dict[str, Any] | None:
  with _failing_as("Failed to load asset"):
    rows = await repository.asset_rows(session, company_id, asset_id=UUID(asset_id))
  return rows[0] if rows else None


async def has_posted_depreciation(session: AsyncSession, company_id: UUID, asset_id: str) -> bool:
  """True when the asset's plan has driven a posting: a posted planenlig avskrivning, or a posted nedskrivning (ÅRL
  4:5) that no storno took back. The one predicate that locks the acquisition basis."""
  with _failing_as(f"Failed to check posted depreciation for asset {asset_id}"):
    if await posted_depreciation_asset_ids(session, company_id, [asset_id]):
      return True
  with _failing_as(f"Failed to check posted write-downs for asset {asset_id}"):
    adjustments = await repository.asset_value_adjustments(session, company_id, asset_id=UUID(asset_id))
  return bool(effective_adjustments({"value_adjustments": adjustments}))


async def get_asset_delete_block(session: AsyncSession, company_id: UUID, asset: Mapping[str, Any]) -> AssetReachedBooks | None:
  """Why the asset may not be deleted, None when it never reached the books."""
  return asset_delete_block_reason(asset, False) or asset_delete_block_reason(asset, await has_posted_depreciation(session, company_id, asset["id"]))


# ── Own development and account defaults ─────────────────────────


async def assert_own_development_allowed(session: AsyncSession, company_id: UUID, acquired_on: str | None) -> None:
  """Refuses own development expenditure where it may not be capitalised: the year the asset was acquired in must be a
  K3 year (BFNAR 2016:10 10.4 forbids it under K2; a later year elected K3 does not make it one) on the
  aktiveringsmodell (K3 18.7)."""
  with _failing_as(f"Failed to load accounting framework for company {company_id}"):
    model = await repository.development_expenditure_model(session, company_id)
  if await framework_on_date(session, company_id, acquired_on) != "k3":
    raise AssetOwnDevelopmentRefusedError("k2")
  if model != "capitalise":
    raise AssetOwnDevelopmentRefusedError("model")


async def _default_accounts(
  session: AsyncSession, company_id: UUID, category: str, acquired_on: str | None, *, internally_generated: bool = False
) -> dict[str, str]:
  """The defaults for a create or a category change: a purchased intangible is the acquired pair 1090/1099 under either
  framework, own development needs K3 and the aktiveringsmodell, every other category follows the company's chart."""
  if category != "immaterial":
    return await chart_aware_default_accounts(session, company_id, category, DEFAULT_ACCOUNTS_BY_CATEGORY[category])
  if not internally_generated:
    return DEFAULT_ACCOUNTS_BY_CATEGORY[category]
  await assert_own_development_allowed(session, company_id, acquired_on)
  return OWN_DEVELOPMENT_ACCOUNTS


def _start_date_column(start: str | None, acquisition_date: str) -> str | None:
  """The stored start date: None when it is the acquisition date."""
  return start if start and start > acquisition_date else None


# ── Create ───────────────────────────────────────────────────────


async def create_asset(session: AsyncSession, company_id: UUID, user_id: UUID, body: Mapping[str, Any]) -> dict[str, Any]:
  """Register an asset (`body` is CreateAssetSchema's parse output) and return its row. Accounts not stated follow the
  category (_default_accounts), and every account is in the company's chart before the row is written. No journal entry:
  the acquisition is already in the books (bank payment or supplier invoice).

  With K3 components (17.4) the component rows are written too, and the database writes their sums back onto the asset
  row (cost, opening, k3_components)."""
  if not land_row_valid(body):
    raise AssetLandInvalidError()
  acquired_on, components = body["acquisition_date"], body.get("k3_components")
  defaults = await _default_accounts(session, company_id, body["category"], acquired_on, internally_generated=bool(body.get("internally_generated")))
  accounts = {column: defaults[part] if body.get(column) is None else body[column] for part, column in _ACCOUNT_COLUMNS.items()}
  # An explicit own-development account is the same choice as the flag.
  if not body.get("internally_generated") and is_own_development_account(body.get("bas_asset_account")):
    await assert_own_development_allowed(session, company_id, acquired_on)

  start_date = _start_date_column(body.get("depreciation_start_date"), acquired_on)
  row: dict[str, Any] = {
    "user_id": user_id,
    "company_id": company_id,
    "name": body["name"],
    "category": body["category"],
    "acquisition_date": acquired_on,
    "depreciation_method": "linear",
    "restvarde_target": None,
    **accounts,
    "notes": body.get("notes"),
    # What the fond för utvecklingsutgifter follows.
    "own_development": is_own_development_account(accounts["bas_asset_account"]),
    "acquisition_type": body.get("acquisition_type") or "purchase",
  }
  opening_amount, opening_date = body.get("opening_accumulated_depreciation"), body.get("opening_depreciation_date")
  if components:
    # The components carry the salvage values, lives and openings; the asset row shows cost and opening as their sums once they are written.
    # An asset-level start date is the default of the components that state none.
    dated = [{**c, "depreciation_start_date": c.get("depreciation_start_date") or start_date} for c in components] if start_date else components
    components = resolve_component_openings(dated, opening_amount, opening_date, acquired_on)
    row |= {
      "acquisition_cost": round_ore(sum((component["cost"] for component in components), Decimal(0))),
      "salvage_value": 0,
      "useful_life_months": body["useful_life_months"],
      **opening_columns(0, None),
    }
  else:
    row |= {
      "acquisition_cost": body["acquisition_cost"],
      "salvage_value": amount_of(body.get("salvage_value")),
      # Mark has no limited useful life: 0 months, never depreciated.
      "useful_life_months": 0 if body["category"] == "land" else body["useful_life_months"],
      "depreciation_start_date": start_date,
      **opening_columns(opening_amount, opening_date),
    }

  await ensure_asset_accounts_in_chart(session, company_id, user_id, list(accounts.values()))
  async with session.begin_nested():
    with _failing_as("Failed to create asset"):
      asset_id = await repository.insert_asset(session, row)
    if components:
      owner = {"user_id": user_id, "company_id": company_id, "asset_id": asset_id}
      with _failing_as("Failed to create asset components"):
        await repository.insert_asset_components(session, [{**owner, **component_columns(c, acquired_on, i)} for i, c in enumerate(components)])
  asset = await _written_asset(session, company_id, str(asset_id))
  if not components:
    # A plain asset is answered as its bare row (`select('*')`).
    del asset["components"], asset["value_adjustments"]
  return asset


async def _written_asset(session: AsyncSession, company_id: UUID, asset_id: str) -> dict[str, Any]:
  asset = await get_asset(session, company_id, asset_id)
  if asset is None:
    raise AssetNotFoundError()
  return asset


# ── Update ───────────────────────────────────────────────────────


async def update_asset(session: AsyncSession, company_id: UUID, asset_id: str, body: Mapping[str, Any], *, user_id: UUID | None = None) -> dict[str, Any]:
  """Change an asset (`body` is UpdateAssetSchema's parse output: only the keys the caller sent) and return its row.
  `user_id` is who acts: who registers a component or an account the patch adds and who marks own development; the
  asset's owner when omitted.

  The acquisition basis (date, cost, category, start date, opening) is refused with AssetCorrectionBlockedError once it
  has driven a posting; a changed life or salvage value is a prospective change and stays allowed. The checks come first,
  then every write in one savepoint: the asset row, its components, the own-development mark."""
  patch = {key: value for key, value in body.items() if key != "own_development"}
  own_mark: bool | None = body.get("own_development")
  if patch.keys() <= {"name", "notes", "acquisition_type", "restvarde_target"} and own_mark is None:
    async with session.begin_nested():
      await _update_row(session, company_id, asset_id, patch)
    return await _written_asset(session, company_id, asset_id)

  existing = await get_asset(session, company_id, asset_id)
  if existing is None:
    raise RuntimeError("Asset not found")
  acting_user = user_id or UUID(existing["user_id"])

  # A component asset's cost, salvage value and opening are the sum of its components, written back by the database: the
  # patch reaches them through the components.
  component_patch: ComponentPatchPlan | None = None
  if "k3_components" in patch or has_components(existing):
    component_patch = plan_component_patch(existing, patch)
    patch = component_patch.remaining
  component_asset = component_patch is not None and component_patch.component_asset

  patch = _with_start_date_and_life(existing, patch, component_patch)
  await _check_basis_correction(session, company_id, existing, patch)
  if not component_asset:
    patch = _with_opening(existing, patch)

  # The BAS triple is category-scoped (INK2R mapping and the engine's defaults depend on it): a new category without
  # explicit accounts takes its defaults, as a create does.
  acquired_on = patch.get("acquisition_date", existing["acquisition_date"])
  if patch.get("category", existing["category"]) != existing["category"] and not any(column in patch for column in _ACCOUNT_COLUMNS.values()):
    defaults = await _default_accounts(session, company_id, patch["category"], acquired_on)
    patch |= {column: defaults[part] for part, column in _ACCOUNT_COLUMNS.items()}
  account = patch.get("bas_asset_account", existing["bas_asset_account"])
  account_moves = account != existing["bas_asset_account"]
  # Moving the asset onto an own-development account (101x) is capitalising own development: the same rule as a create.
  if account_moves and is_own_development_account(account):
    await assert_own_development_allowed(session, company_id, acquired_on)
  _check_accounts(existing, patch)
  moved_onto = [patch[column] for column in _ACCOUNT_COLUMNS.values() if patch.get(column)]
  if moved_onto:
    await ensure_asset_accounts_in_chart(session, company_id, acting_user, moved_onto)
  if own_mark:
    if not is_own_development_account(account):
      raise AssetOwnDevelopmentAccountError()
    await assert_own_development_allowed(session, company_id, acquired_on)

  # Own development follows the asset account: moving onto 101x is capitalising it, moving off ends it. An explicit mark
  # in the same patch decides, on 101x only.
  values = {**patch, "own_development": is_own_development_account(account) and own_mark is not False} if account_moves else patch
  async with session.begin_nested():
    # The asset row first: a corrected acquisition date is in place before an original component follows it (a component is
    # never acquired before its asset).
    if patch or (component_patch is None and own_mark is None):
      await _update_row(session, company_id, asset_id, values)
    if component_patch is not None:
      await _execute_component_patch(session, company_id, existing, component_patch, acting_user)
    if own_mark is not None and not account_moves and own_mark != existing["own_development"]:
      await _set_own_development_mark(session, company_id, asset_id, own_mark, user_id)
  return await _written_asset(session, company_id, asset_id)


async def _update_row(session: AsyncSession, company_id: UUID, asset_id: str, values: Mapping[str, Any]) -> None:
  try:
    with _failing_as("Failed to update asset"):
      found = await repository.update_asset(session, company_id, UUID(asset_id), values)
  except RuntimeError as failure:
    cause = failure.__cause__
    # A posting that won the race: the database refuses the basis under the row lock.
    if isinstance(cause, DBAPIError) and pg_error_code(cause) == "PT409" and pg_error_message(cause) == "ASSET_CORRECTION_BLOCKED":
      raise AssetCorrectionBlockedError("depreciation_posted") from None
    raise
  if not found:
    raise RuntimeError(f"Failed to update asset: {SINGLE_ROW_MESSAGE}")


def _with_start_date_and_life(existing: Mapping[str, Any], patch: dict[str, Any], component_patch: ComponentPatchPlan | None) -> dict[str, Any]:
  """The patch with its start date as stored (only when it is after the acquisition date; a component asset states it per
  component) and mark's life of 0 months. Refuses a land row with anything a depreciated asset has (land_row_valid; the DB
  CHECK as well), and any other asset without a life."""
  patch = dict(patch)
  if "depreciation_start_date" in patch:
    if component_patch is not None and component_patch.component_asset and patch["depreciation_start_date"]:
      raise AssetComponentsInvalidError(["Ange startdatum för avskrivning per komponent."])
    acquired_on = patch.get("acquisition_date", existing["acquisition_date"])
    patch["depreciation_start_date"] = _start_date_column(patch["depreciation_start_date"], acquired_on)

  category = patch.get("category", existing["category"])
  if category == "land":
    patch["useful_life_months"] = 0
  elif (existing["category"] == "land" or "useful_life_months" in patch) and not patch.get("useful_life_months", 0) > 0:
    raise AssetLandInvalidError()
  final = {
    **{key: existing.get(key) for key in ("salvage_value", "opening_accumulated_depreciation", "depreciation_start_date", "k3_components")},
    **patch,
    "category": category,
  }
  if component_patch is not None:
    final["k3_components"] = component_patch.component_asset
  if not land_row_valid(final):
    raise AssetLandInvalidError()
  return patch


async def _check_basis_correction(session: AsyncSession, company_id: UUID, existing: Mapping[str, Any], patch: Mapping[str, Any]) -> None:
  """The acquisition basis may be corrected while it has driven no posting. Credits on the 12x9 account that the engine
  did not post (imported history, an opening balance, a hand-booked avskrivning or rättelse) carry no link to the row: the
  register accounts for them through the opening amount, corrected in the same patch."""
  corrected = {"category", "acquisition_date", "acquisition_cost", "opening_accumulated_depreciation", "opening_depreciation_date"}
  moves_start = "depreciation_start_date" in patch and patch["depreciation_start_date"] != existing["depreciation_start_date"]
  if not moves_start and corrected.isdisjoint(patch):
    return
  if existing["disposed_at"]:
    raise AssetCorrectionBlockedError("disposed")
  if await has_posted_depreciation(session, company_id, existing["id"]):
    raise AssetCorrectionBlockedError("depreciation_posted")


def _with_opening(existing: Mapping[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
  """The patch with its opening pair as stored, judged on the row as it will END UP: a patch that lowers the cost (or
  raises the restvärde) below the stored opening amount is refused like a bad opening amount itself, and a cleared date
  fails here instead of falling back to the stored one. The row judged has no components (a component asset's opening is
  judged per component), also when the patch is what removes them."""
  touched = "opening_accumulated_depreciation" in patch or "opening_depreciation_date" in patch
  final = {**existing, **patch}
  opening = opening_columns(final["opening_accumulated_depreciation"], final["opening_depreciation_date"]) if touched else {}
  issues = validate_opening_depreciation({**final, **opening, "k3_components": None})
  if issues:
    raise AssetOpeningDepreciationInvalidError(issues)
  return {**patch, **opening}


def _check_accounts(existing: Mapping[str, Any], patch: Mapping[str, Any]) -> None:
  """Every account the patch names is within its final category's BAS range, and the acquisition and accumulated accounts
  stay apart."""
  category = patch.get("category", existing["category"])
  named = {part: patch[column] for part, column in _ACCOUNT_COLUMNS.items() if patch.get(column)}
  for part, account in named.items():
    span = BAS_RANGES_BY_CATEGORY[category][part]
    if not in_bas_range(account, span):
      raise RuntimeError(f"{_ACCOUNT_COLUMNS[part]} {account} is outside {span[0]}-{span[1]} for {category}")
  if named and patch.get("bas_asset_account", existing["bas_asset_account"]) == patch.get("bas_accumulated_account", existing["bas_accumulated_account"]):
    raise RuntimeError("bas_asset_account and bas_accumulated_account must be different accounts")


@contextmanager
def component_writes(asset: Mapping[str, Any], message: str) -> Iterator[None]:
  """A write to the component register: the database refuses a component that has reached the books."""
  try:
    with _failing_as(message):
      yield
  except RuntimeError as failure:
    if isinstance(failure.__cause__, DBAPIError) and pg_error_code(failure.__cause__) in ("PT409", "23514"):
      raise AssetCorrectionBlockedError("disposed" if asset["disposed_at"] else "depreciation_posted") from None
    raise


async def _execute_component_patch(session: AsyncSession, company_id: UUID, asset: Mapping[str, Any], plan: ComponentPatchPlan, user_id: UUID) -> None:
  asset_id = UUID(asset["id"])
  with component_writes(asset, "Failed to update asset components"):
    if plan.deletes:
      await repository.delete_asset_components(session, company_id, asset_id, [UUID(component_id) for component_id in plan.deletes])
    for row in plan.updates:
      await repository.update_asset_component(session, company_id, asset_id, UUID(row.id), row.changes)
    if plan.inserts:
      owner = {"user_id": user_id, "company_id": company_id, "asset_id": asset_id}
      await repository.insert_asset_components(
        session, [{**owner, **component_columns(new.component, plan.final_date, new.sort_order)} for new in plan.inserts]
      )


async def _set_own_development_mark(session: AsyncSession, company_id: UUID, asset_id: str, own: bool, user_id: UUID | None) -> None:
  """Mark or unmark an asset as own development through set_asset_own_development, whose trigger writes the audit_log row
  with who did it."""
  actor = get_actor()
  try:
    await asset_rpc.set_asset_own_development(session, company_id, asset_id, own, user_id, actor.type if actor else None, actor.label if actor else None)
  except RpcError as error:
    if error.message == "OWN_DEVELOPMENT_ACCOUNT":
      raise AssetOwnDevelopmentAccountError() from None
    if error.message == "OWN_DEVELOPMENT_NOT_CAPITALISED":
      raise AssetOwnDevelopmentRefusedError("model") from None
    if error.message == "ASSET_NOT_FOUND":
      raise AssetNotFoundError() from None
    raise RuntimeError(f"Kunde inte markera tillgången som eget utvecklingsarbete: {error.message}") from error


# ── Register-only delete ─────────────────────────────────────────


async def delete_never_posted_asset(session: AsyncSession, company_id: UUID, asset_id: str) -> dict[str, Any]:
  """Delete an asset that never reached the books, with its unposted schedule drafts, and return its row as it was.

  The anläggningsregister is sidoordnad bokföring (BFL 5 kap. 4 §, BFNAR 2013:2 kap. 4): a row becomes
  räkenskapsinformation once it drives a voucher, and then only disposal and storno remain (AssetDeleteBlockedError). The
  RPC decides that under the asset row lock the postings take; the read before it decides nothing."""
  asset = await _written_asset(session, company_id, asset_id)
  try:
    outcome: str = await asset_rpc.delete_never_posted_asset(session, company_id, asset_id)
  except RpcError as error:
    raise RuntimeError(f"Failed to delete asset {asset_id}: {error.message}") from error
  match outcome:
    case "deleted":
      return asset
    case "disposed" | "depreciation_posted":
      raise AssetDeleteBlockedError(outcome)
    case "not_found":
      raise AssetNotFoundError()
    case _:
      raise RuntimeError(f"Failed to delete asset {asset_id}: unexpected outcome {outcome}")


# ── Disposal ─────────────────────────────────────────────────────


async def preview_asset_disposal(session: AsyncSession, company_id: UUID, asset_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """{asset, fiscal_period, plan}: everything a disposal needs before anything is written (build_asset_disposal_plan), so
  what an approver sees is exactly what dispose_asset books, refusals included."""
  asset = await _written_asset(session, company_id, asset_id)
  if asset["disposed_at"]:
    raise AssetAlreadyDisposedError()
  with _failing_as("Failed to load disposal context"):
    periods = await repository.fiscal_period_spans(session, company_id)
    schedules = await repository.asset_depreciation_schedules(session, company_id, UUID(asset_id))
  fiscal_period = next((period for period in periods if period["id"] == input_["fiscal_period_id"]), None)
  if fiscal_period is None:
    raise RuntimeError("Fiscal period not found")
  # A component asset's posted history per component (K3 17.4).
  posted = [row["id"] for row in schedules if row["journal_entry_id"]] if has_components(asset) else []
  splits = await load_component_splits(session, company_id, posted)
  plan = build_asset_disposal_plan(
    asset=asset,
    proceeds_account=input_.get("proceeds_account") or await resolve_primary_bank_account(session, company_id, log),
    input_=input_,
    fiscal_period=fiscal_period,
    periods=periods,
    schedules=schedules,
    component_splits=splits,
  )
  return {"asset": asset, "fiscal_period": fiscal_period, "plan": plan}


async def dispose_asset(session: AsyncSession, company_id: UUID, user_id: UUID, asset_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Sell, scrap or transfer an asset (`input_` is DisposeAssetSchema's parse output): one voucher, committed together
  with the register update. Returns {asset, disposal_entry, gain_or_loss}; disposal_entry is None when nothing needed
  booking (a fully depreciated asset without value scrapped for nothing)."""
  preview = await preview_asset_disposal(session, company_id, asset_id, input_)
  asset, plan = preview["asset"], preview["plan"]
  notes = _component_notes(asset)

  draft: engine.Entry | None = None
  if plan["lines"]:
    draft = await posting_port.draft_journal_entry(
      session,
      company_id,
      user_id,
      event=lambda: asset_disposal_business_event(asset["id"], input_, plan, link_basis_columns("user_created")),
      input_={
        "fiscal_period_id": input_["fiscal_period_id"],
        "entry_date": input_["disposed_at"],
        "description": f"Avyttring av tillgång: {asset['name']}",
        "source_type": "system",
        "lines": plan["lines"],
        **({"notes": notes} if notes else {}),
      },
    )

  jamkning = plan["jamkning"]
  register = {
    "asset_id": asset_id,
    "fiscal_period_id": input_["fiscal_period_id"],
    "disposal_type": input_["disposal_type"],
    "disposed_at": input_["disposed_at"],
    "disposed_proceeds": plan["proceeds_gross"],
    "proceeds_vat": plan["proceeds_vat"],
    "vat_treatment": plan["vat_treatment"],
    "current_depreciation": plan["current_depreciation"],
    "jamkning_amount": jamkning["amount"],
    "jamkning_direction": jamkning["direction"],
    "jamkning_remaining_years": jamkning["remaining_years"],
    "jamkning_total_years": jamkning["total_years"],
    "jamkning_original_input_vat": input_.get("jamkning_original_input_vat"),
    "jamkning_original_deduction_percent": input_.get("jamkning_original_deduction_percent"),
    "jamkning_new_deduction_percent": jamkning["new_deduction_percent"],
    **({"components": plan["components"]} if "components" in plan else {}),
  }
  try:
    entry = await posting_port.commit_sql_posting(session, company_id, user_id, fn="commit_asset_disposal", args=[draft["id"] if draft else None, register])
  except Exception:
    if draft:
      await engine.cancel_failed_draft(session, draft["id"])
    raise
  return {"asset": await _written_asset(session, company_id, asset_id), "disposal_entry": entry, "gain_or_loss": plan["gain_or_loss"]}


def _component_notes(asset: Mapping[str, Any]) -> str | None:
  """The voucher's notes for an asset depreciated per component: the components the disposal takes off the books, so an
  auditor can trace them."""
  components = active_components_of(asset)
  if not components:
    return None
  lives = [f"{c.useful_life_months} mån" if c.useful_life_months is not None else "skrivs inte av" for c in components]
  listed = "; ".join(f"{c.name} ({js_number(to_double(c.cost))} kr / {life})" for c, life in zip(components, lives, strict=True))
  return f"K3-komponenter: {listed}"
