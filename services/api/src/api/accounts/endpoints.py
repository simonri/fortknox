"""Chart of accounts routes (ports of src/app/api/bookkeeping/account-balances and accounts/**, ledger.api.01):

  GET    /bookkeeping/account-balances      per-account saldo as of a date (the journal-entry form)
  GET    /bookkeeping/accounts              the chart (?class, ?active)
  POST   /bookkeeping/accounts              create one account
  PUT    /bookkeeping/accounts/{number}     sparse edit of one account
  DELETE /bookkeeping/accounts/{number}     hard-delete an unused, non-system account
  POST   /bookkeeping/accounts/activate     batch-activate BAS accounts
  POST   /bookkeeping/accounts/deactivate   batch-deactivate accounts
  POST   /bookkeeping/accounts/oss-countries the EU country (and rate) of OSS accounts (ledger.api.09)
  GET    /bookkeeping/accounts/bas-catalog  the BAS 2026 catalogue for the account picker
  GET    /bookkeeping/accounts/bas-lookup   resolve numbers against the chart, then BAS
  POST   /bookkeeping/accounts/prune        preview or delete unused accounts
  GET    /bookkeeping/accounts/reference    the chart's activation status per account
  GET    /bookkeeping/accounts/usage        per-account posting counts

The write rules live in api.accounts.chart_of_accounts_service, shared with the v1 operations and the MCP tools.
Success shapes are the legacy `{ data }` / `{ success: true }` the kontoplan UI reads; operation failures answer the
canonical `{ error: { code, message } }` envelope, the legacy routes `{ error: string }`.
"""

from datetime import date
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DBAPIError
from sqlalchemy.types import Text
from starlette.responses import Response

from api.accounts import chart_of_accounts_service as coa
from api.accounts.account_classifier import js_parse_int
from api.accounts.bas_reference import BAS_REFERENCE, get_bas_reference, is_standard_bas_account
from api.accounts.budget_line_counts import get_account_budget_line_counts
from api.accounts.ops import LedgerOperationContext, OperationOutcome, attempt, db_message
from api.accounts.schemas import AccountListQuerySchema, ActivateAccountsSchema, DeactivateAccountsSchema
from api.accounts.usage import get_account_usage_counts
from api.agent import service as operations
from api.common.api_schemas.periods import (
  AccountBalancesQuerySchema,
  CreateAccountSchema,
  PruneAccountsSchema,
  SetOssAccountCountriesSchema,
  UpdateAccountSchema,
)
from api.common.error_messages import get_error_message
from api.common.gl_lines import get_account_period_activity
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.sparse_patch import sparse_patch_body
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import ZodValidationError, parse, zod_output
from api.companies.accounts import list_company_accounts
from api.money import js_round2
from api.reports import service as reports
from api.vat import service as vat_service

router = APIRouter(tags=["accounts"])

_NUMBERS = bindparam("numbers", type_=ARRAY(Text()))
# String.prototype.trim's WhiteSpace and LineTerminator set.
_JS_TRIM = "\t\n\v\f\r                  　﻿"


def _json(data: Any, status_code: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code, headers=headers)


def _legacy_error(message: Any, status_code: int = 500, **extra: Any) -> JSONResponse:
  return _json({"error": message, **extra}, status_code)


def _op_ctx(ctx: RouteContext) -> LedgerOperationContext:
  return LedgerOperationContext(session=ctx.session, company_id=ctx.company_id, log=ctx.log, user_id=ctx.user.id)


def _outcome_response(outcome: OperationOutcome, ctx: RouteContext) -> Response | None:
  """The failure envelope or the dry-run preview; None for a success the route shapes itself."""
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return None


# ── account-balances ─────────────────────────────────────────────────────────────────────────────────────────


@router.get("/bookkeeping/account-balances", summary="Per-account saldo as of a date", response_model=None)
@with_route_context("bookkeeping.account_balances")
async def account_balances(request: Request, ctx: RouteContext) -> Response:
  """Mirrors the trial-balance model: balance-sheet accounts (class 1-2) are IB + period activity through as_of; P&L
  accounts (class 3-8) are period activity only (P&L resets each räkenskapsår; a since-inception sum would violate
  BFNAR 2013:2). IB comes from getOpeningBalances so SIE-imported and year-end-closed companies behave identically,
  and the opening-balance entry is excluded from the period activity so its lines are not counted twice."""
  log, session, company_id = ctx.log, ctx.session, ctx.company_id
  try:
    params = validate_query(request.query_params, AccountBalancesQuerySchema, log=log, operation="bookkeeping.account_balances")
  except ValidationFailed as failed:
    return failed.response
  accounts: list[str] = params.accounts
  as_of = date.fromisoformat(params.as_of)

  # The fiscal period containing as_of, whatever its state: a reference saldo is wanted for closed periods too.
  period_read = await attempt(
    session,
    """
      SELECT id, period_start, period_end, opening_balance_entry_id FROM fiscal_periods
      WHERE company_id = :c AND period_start <= :as_of AND period_end >= :as_of
      ORDER BY period_start DESC LIMIT 1
    """,
    {"c": company_id, "as_of": as_of},
  )
  if period_read.error is not None:
    log.error("fiscal period lookup failed", companyId=str(company_id), as_of=params.as_of, error=db_message(period_read.error))
    return _legacy_error("Internal server error")
  period = period_read.first

  # No period anchor: no meaningful IB, zeros so the UI degrades cleanly.
  if not period:
    return _json({"data": [{"account_number": n, "balance": 0} for n in accounts]})

  coa_read = await attempt(
    session,
    text("SELECT account_number, account_class FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:numbers)").bindparams(_NUMBERS),
    {"c": company_id, "numbers": accounts},
  )
  if coa_read.error is not None:
    log.error("chart of accounts lookup failed", companyId=str(company_id), error=db_message(coa_read.error))
    return _legacy_error("Internal server error")
  account_class = {row["account_number"]: row["account_class"] for row in coa_read.rows}

  try:
    opening = await reports.get_opening_balances(
      session,
      company_id,
      {"period_start": period["period_start"].isoformat(), "opening_balance_entry_id": period["opening_balance_entry_id"]},
    )
  except Exception as err:
    log.error("opening-balance computation failed", companyId=str(company_id), period_id=str(period["id"]), error=str(err))  # noqa: TRY400
    return _legacy_error("Internal server error")

  ob_entry_id = UUID(str(opening["obEntryId"])) if opening.get("obEntryId") else None

  # Activity from period_start through as_of, without the OB entry (its lines are already in the opening balances).
  try:
    async with session.begin_nested():
      activity_rows = await get_account_period_activity(session, company_id, period["period_start"], as_of, accounts, ob_entry_id)
  except DBAPIError as err:
    log.error("period activity lookup failed", companyId=str(company_id), period_id=str(period["id"]), error=db_message(err))  # noqa: TRY400
    return _legacy_error("Internal server error")
  activity = {row.account_number: (float(row.debit or 0), float(row.credit or 0)) for row in activity_rows}

  data = []
  for account_number in accounts:
    # Accounts not in the company's chart (system accounts typed by hand) take the class of their first digit.
    klass = account_class.get(account_number)
    if klass is None:
      klass = js_parse_int(account_number[:1]) or 0
    is_balance_sheet = 1 <= klass <= 2
    ib = opening["balances"].get(account_number) if is_balance_sheet else None
    ib_debit, ib_credit = (float(ib["debit"]), float(ib["credit"])) if ib else (0.0, 0.0)
    act_debit, act_credit = activity.get(account_number, (0.0, 0.0))
    # Doubles, as the TS summed them; Math.round(net * 100) / 100.
    net = ib_debit - ib_credit + act_debit - act_credit
    data.append({"account_number": account_number, "balance": js_round2(net)})
  return _json({"data": data})


# ── the chart ────────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/bookkeeping/accounts", summary="The company's chart of accounts", response_model=None)
@with_route_context("bookkeeping.accounts.list")
async def list_chart_accounts(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, AccountListQuerySchema, log=ctx.log, operation="bookkeeping.accounts.list")
  except ValidationFailed as failed:
    return failed.response
  account_class = int(query.account_class) if query.account_class is not None else None
  active_only = query.active != "false"
  # One round trip: list_company_accounts aggregates the whole list server-side. Accounted fell back to a paged read
  # when the RPC was not deployed (PGRST202); here the query always exists.
  try:
    async with ctx.session.begin_nested():
      data = await list_company_accounts(ctx.session, ctx.company_id, active_only, account_class)
  except DBAPIError as err:
    # `throw new Error(rpc.error.message)`: a plain Error carrying the database's message only.
    return _legacy_error(get_error_message(Exception(db_message(err))))
  return _json({"data": data})


@router.post("/bookkeeping/accounts", summary="Create an account", response_model=None)
@with_route_context("bookkeeping.accounts.create", require_write=True)
async def create_chart_account(request: Request, ctx: RouteContext) -> Response:
  """Create one account. The rules (class/type fit, VAT treatment and momsruta fit, BAS prefill, duplicate vs
  deactivated duplicate) live in chart_of_accounts_service, shared with the v1 operation accounts.create."""
  try:
    body = zod_output(await validate_body(request, CreateAccountSchema, log=ctx.log, operation="bookkeeping.accounts.create"))
  except ValidationFailed as failed:
    return failed.response
  # The Kontoplan dialog's accounts have always been labelled k1, which keeps a hand-added account out of the prune
  # dialog's preselection.
  outcome = await coa.create_account(_op_ctx(ctx), {**body, "plan_type": body.get("plan_type") or "k1"})
  return _outcome_response(outcome, ctx) or _json({"data": outcome.data})


@router.put("/bookkeeping/accounts/{number}", summary="Edit an account", response_model=None)
@with_route_context("bookkeeping.accounts.update", require_write=True)
async def update_chart_account(request: Request, ctx: RouteContext, number: str) -> Response:
  # Only the fields the caller actually named reach the update: an explicit null (clearing sru_code, the VAT
  # defaults or the description) survives, a default can never rewrite a field the caller left out.
  try:
    patch = await validate_body(request, sparse_patch_body(UpdateAccountSchema), log=ctx.log, operation="bookkeeping.accounts.update")
  except ValidationFailed as failed:
    return failed.response
  outcome = await coa.update_account(_op_ctx(ctx), number, patch)
  return _outcome_response(outcome, ctx) or _json({"data": outcome.data})


@router.delete("/bookkeeping/accounts/{number}", summary="Delete an unused account", response_model=None)
@with_route_context("bookkeeping.accounts.delete", require_write=True)
async def delete_chart_account(ctx: RouteContext, number: str) -> Response:
  """An account with journal lines in this company must be deactivated instead (PUT is_active=false)."""
  outcome = await coa.delete_account(_op_ctx(ctx), number)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return _json({"success": True})


async def _raw_json(request: Request) -> Any:
  """`await request.json().catch(() => null)`."""
  try:
    return json_parse(await request.body())
  except (ValueError, RecursionError):
    return None


@router.post("/bookkeeping/accounts/activate", summary="Batch-activate BAS accounts", response_model=None)
@with_route_context("bookkeeping.accounts.activate", require_write=True)
async def activate_accounts(request: Request, ctx: RouteContext) -> Response:
  """Inserts BAS accounts missing from the chart, reactivates inactive ones, skips active ones; unknown numbers are
  reported in `unknown` so activate-and-retry flows can surface them."""
  try:
    parsed = parse(ActivateAccountsSchema, await _raw_json(request))
  except ZodValidationError:
    return _legacy_error("account_numbers array required", 400)
  outcome = await coa.activate_accounts(_op_ctx(ctx), parsed.account_numbers)
  shaped = _outcome_response(outcome, ctx)
  if shaped:
    return shaped
  accounts, counts = outcome.data["accounts"], {k: v for k, v in outcome.data.items() if k != "accounts"}
  return _json({"data": accounts, **counts})


@router.post("/bookkeeping/accounts/deactivate", summary="Batch-deactivate accounts", response_model=None)
@with_route_context("bookkeeping.accounts.deactivate", require_write=True)
async def deactivate_accounts(request: Request, ctx: RouteContext) -> Response:
  """The post-migration sweep (#2186): system accounts are never deactivated here, used accounts only with
  include_used, already-inactive numbers are counted and numbers not in the chart reported in `unknown`."""
  try:
    parsed = parse(DeactivateAccountsSchema, await _raw_json(request))
  except ZodValidationError:
    return _legacy_error("account_numbers array required", 400)
  outcome = await coa.deactivate_accounts(_op_ctx(ctx), parsed.account_numbers, parsed.include_used)
  shaped = _outcome_response(outcome, ctx)
  if shaped:
    return shaped
  accounts, counts = outcome.data["accounts"], {k: v for k, v in outcome.data.items() if k != "accounts"}
  return _json({"data": accounts, **counts})


@router.post("/bookkeeping/accounts/oss-countries", summary="Set the EU country of OSS accounts", response_model=None)
@with_route_context("bookkeeping.accounts.oss_countries", require_write=True)
async def set_oss_account_countries(request: Request, ctx: RouteContext) -> Response:
  """Port of src/app/api/bookkeeping/accounts/oss-countries/route.ts (ledger.api.09). Says which EU country each OSS
  account is for, from the OSS underlag's "Konton per land": { accounts: [{ account_number, country, vat_rate? }] }.
  A sales account with VAT code OSS takes a country and its rate in percent, a 26xx VAT account a country (or EU) and
  no rate, and null clears either. The rules live in lib/vat/oss-account-countries.ts (api.vat.service), shared with
  the v1 operation accounts.oss-countries and gnubok_set_oss_account_countries."""
  try:
    body = zod_output(await validate_body(request, SetOssAccountCountriesSchema, log=ctx.log, operation="bookkeeping.accounts.oss_countries"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await vat_service.set_oss_account_countries(_op_ctx(ctx), body["accounts"])
  return _outcome_response(outcome, ctx) or _json({"data": outcome.data})


# ── BAS catalogue and lookup ─────────────────────────────────────────────────────────────────────────────────

_BAS_CATALOG = [
  {
    "account_number": a["account_number"],
    "account_name": a["account_name"],
    "account_class": a["account_class"],
    "account_group": a["account_group"],
    "description": a["description"],
  }
  for a in BAS_REFERENCE
]


@router.get("/bookkeeping/accounts/bas-catalog", summary="The BAS 2026 catalogue", response_model=None)
@with_route_context("bookkeeping.accounts.bas_catalog")
async def bas_catalog(ctx: RouteContext) -> Response:
  """The full BAS 2026 catalogue projected to what the AccountCombobox searches and renders, so the manual
  bookkeeping flow surfaces accounts by name before they are in the chart. Static reference data, identical for
  every company, cached hard on the client; still behind the route context (auth, MFA)."""
  return _json({"data": _BAS_CATALOG}, headers={"Cache-Control": "private, max-age=86400"})


@router.get("/bookkeeping/accounts/bas-lookup", summary="Resolve account numbers for activation", response_model=None)
@with_route_context("bookkeeping.accounts.bas-lookup")
async def bas_lookup(request: Request, ctx: RouteContext) -> Response:
  """Each number's label and whether it can be activated: the company's own chart first (a row there is activatable
  even when it is custom or deactivated; its own name wins), then the BAS reference. Numbers in neither come back
  with account_name null and known false. `in_chart` / `is_active` tell "will be added" from "will be reactivated"."""
  raw = request.query_params.get("numbers") or ""
  numbers = list(dict.fromkeys(part for part in (s.strip(_JS_TRIM) for s in raw.split(",")) if part))
  if not numbers:
    return _json({"data": []})
  # The BAS catalogue is ~1,286 accounts: anything past 2000 is abuse.
  if len(numbers) > 2000:
    return _legacy_error("Too many account numbers", 400)

  read = await attempt(
    ctx.session,
    text("""
      SELECT account_number, account_name, account_class, account_type, is_active FROM chart_of_accounts
      WHERE company_id = :c AND account_number = ANY(:numbers) ORDER BY account_number
    """).bindparams(_NUMBERS),
    {"c": ctx.company_id, "numbers": numbers},
  )
  if read.error is not None:
    return _legacy_error(get_error_message(read.error))
  in_chart = {row["account_number"]: row for row in read.rows}

  data: list[dict[str, Any]] = []
  for num in numbers:
    own = in_chart.get(num)
    if own:
      data.append(
        {
          "account_number": own["account_number"],
          "account_name": own["account_name"],
          "account_class": own["account_class"],
          "account_type": own["account_type"],
          "known": True,
          "in_chart": True,
          "is_active": own["is_active"],
        }
      )
      continue
    ref = get_bas_reference(num)
    if not ref:
      data.append({"account_number": num, "account_name": None, "known": False, "in_chart": False, "is_active": False})
      continue
    data.append(
      {
        "account_number": ref["account_number"],
        "account_name": ref["account_name"],
        "account_class": ref["account_class"],
        "account_type": ref["account_type"],
        "known": True,
        "in_chart": False,
        "is_active": False,
      }
    )
  return _json({"data": data})


# ── prune, reference, usage ──────────────────────────────────────────────────────────────────────────────────

DELETE_CHUNK_SIZE = 200


@router.post("/bookkeeping/accounts/prune", summary="Preview or delete unused accounts", response_model=None)
@with_route_context("bookkeeping.accounts.prune", require_write=True)
async def prune_accounts(request: Request, ctx: RouteContext) -> Response:
  """Bulk cleanup of unused accounts ("Rensa oanvända konton") for charts bloated by an import.

  `{dry_run: true}` answers the deletable set (non-system accounts with zero journal usage, draft lines included,
  and no budget lines) and the used remainder. `{dry_run: false, account_numbers}` deletes the requested accounts, re-verifying every
  guard: the client list is a selection from the preview, not an authority, so anything failing the re-check is
  skipped and reported, never deleted and never an error. A used account can never be deleted here: its verifikat
  are immutable under BFL and their lines must keep resolving to an account."""
  log, session, company_id = ctx.log, ctx.session, ctx.company_id
  try:
    body = await validate_body(request, PruneAccountsSchema, log=log, operation="bookkeeping.accounts.prune")
  except ValidationFailed as failed:
    return failed.response

  try:
    accounts = (
      (
        await session.execute(
          text("""
            SELECT account_number, account_name, account_class, plan_type, is_active, is_system_account
            FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number
          """),
          {"c": company_id},
        )
      )
      .mappings()
      .all()
    )

    usage_read: list[dict[str, Any]] | None = None
    try:
      async with session.begin_nested():
        usage_read = await get_account_usage_counts(session, company_id)
    except DBAPIError as usage_error:
      return _legacy_error(get_error_message(usage_error))
    usage_by_account = {u["account_number"]: int(u["usage_count"]) for u in usage_read}

    # An account a budget uses is not unused either (accounted#134). Its lines would go with the account (ON DELETE
    # CASCADE), so it stays.
    budget_usage: list[dict[str, Any]] | None = None
    try:
      async with session.begin_nested():
        budget_usage = await get_account_budget_line_counts(session, company_id)
    except DBAPIError as budget_usage_error:
      return _legacy_error(get_error_message(budget_usage_error))
    budget_lines_by_account = {u["account_number"]: int(u["budget_line_count"]) for u in budget_usage}

    def is_deletable(a: Any) -> bool:
      return not a["is_system_account"] and a["account_number"] not in usage_by_account and a["account_number"] not in budget_lines_by_account

    if body.dry_run:
      deletable = [
        {
          "account_number": a["account_number"],
          "account_name": a["account_name"],
          "account_class": a["account_class"],
          "plan_type": a["plan_type"],
          "is_active": a["is_active"],
          "in_bas_reference": is_standard_bas_account(a["account_number"]),
        }
        for a in accounts
        if is_deletable(a)
      ]
      used = [
        {
          "account_number": a["account_number"],
          "account_name": a["account_name"],
          "is_system_account": a["is_system_account"],
          "usage_count": usage_by_account.get(a["account_number"], 0),
          "budget_line_count": budget_lines_by_account.get(a["account_number"], 0),
        }
        for a in accounts
        if not is_deletable(a)
      ]
      return _json({"data": {"deletable": deletable, "used": used}})

    # Execute: the requested selection intersected with the freshly computed deletable set.
    requested = list(dict.fromkeys(body.account_numbers or []))
    deletable_set = {a["account_number"] for a in accounts if is_deletable(a)}
    existing_set = {a["account_number"] for a in accounts}
    to_delete = [n for n in requested if n in deletable_set]
    skipped = [n for n in requested if n in existing_set and n not in deletable_set]
    not_found = [n for n in requested if n not in existing_set]

    for i in range(0, len(to_delete), DELETE_CHUNK_SIZE):
      chunk = to_delete[i : i + DELETE_CHUNK_SIZE]
      deleted = await attempt(
        session,
        text("DELETE FROM chart_of_accounts WHERE company_id = :c AND is_system_account = false AND account_number = ANY(:numbers)").bindparams(_NUMBERS),
        {"c": company_id, "numbers": chunk},
      )
      if deleted.error is not None:
        # What was already deleted is reported, so the UI can refresh honestly.
        return _legacy_error(get_error_message(deleted.error), data={"deleted": to_delete[:i], "skipped": skipped, "not_found": not_found})

    log.info("unused accounts pruned", deleted=len(to_delete), skipped=len(skipped), notFound=len(not_found))
    return _json({"data": {"deleted": to_delete, "skipped": skipped, "not_found": not_found}})
  except Exception as error:
    return _legacy_error(get_error_message(error))


@router.get("/bookkeeping/accounts/reference", summary="The chart's activation status per account", response_model=None)
@with_route_context("bookkeeping.accounts.reference")
async def accounts_reference(ctx: RouteContext) -> Response:
  """One lightweight row per account the company holds, active or not: `{account_number, is_active,
  is_system_account}`. The BAS catalogue itself is bundled into the client; the kontoplan UI merges this list
  against it for the "BAS-katalog" tab."""
  try:
    rows = (
      await ctx.session.execute(
        text("SELECT account_number, is_active, is_system_account FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number"),
        {"c": ctx.company_id},
      )
    ).mappings()
    return _json({"data": [dict(row) for row in rows]})
  except Exception as error:
    return _legacy_error(get_error_message(error))


@router.get("/bookkeeping/accounts/usage", summary="Per-account posting counts", response_model=None)
@with_route_context("bookkeeping.accounts.usage")
async def accounts_usage(ctx: RouteContext) -> Response:
  """get_account_usage_counts for the active company. Accounts never posted to are absent: that absence is the
  "unused" signal the kontoplan UI and the prune flow key on."""
  try:
    async with ctx.session.begin_nested():
      data = await get_account_usage_counts(ctx.session, ctx.company_id)
  except DBAPIError as error:
    return _legacy_error(get_error_message(error))
  return _json({"data": data})
