"""Cash account routes (ports of src/app/api/cash-accounts/**, banking.api.01):

  GET    /cash-accounts                  the company's cash accounts (?enabled_only=true), each with its bank_connection
  POST   /cash-accounts                  a bank account typed in by hand, or a company card (kind 'card') (201)
  PATCH  /cash-accounts/{id}             verifikationsserie, payee fields, name, invoice_payee, enabled
  DELETE /cash-accounts/{id}             remove an account that never became bookkeeping (?dry_run=true previews)
  POST   /cash-accounts/{id}/primary     make the account the company's primary
  GET    /cash-accounts/payee-defaults   bank-type accounts and the per-currency payee defaults
  PUT    /cash-accounts/payee-defaults   set or clear the default payee account for one currency
  POST   /cash-accounts/{id}/archive     turn an account that must be kept off (?dry_run=true previews; banking.api.10)
  GET    /cash-accounts/ledger-suggestions  the 19xx account the books say a bank account belongs on (banking.api.10)

The rules live in api.cash_accounts.manage, shared with the v1 operations and the MCP tools. Success shapes are
`{ data }`; operation failures answer the canonical `{ error: { code, message } }` envelope.
"""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.responses import Response

from api.agent import service as operations
from api.cash_accounts import invoice_payee, ledger_suggestions, manage
from api.cash_accounts.service import list_for_company
from api.common.api_schemas.settings import (
  CreateCashAccountRequestSchema,
  LedgerSuggestionsQuerySchema,
  RemoveCashAccountQuerySchema,
  SetInvoicePayeeDefaultSchema,
  UpdateCashAccountSchema,
  split_create_cash_account_request,
)
from api.common.errors import error_response, error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import zod_output
from api.invoices.service import OperationOutcome

router = APIRouter(tags=["cash-accounts"])


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


def _op_ctx(ctx: RouteContext) -> manage.CashAccountOperationContext:
  return manage.CashAccountOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _answer(outcome: OperationOutcome, ctx: RouteContext, status_code: int = 200) -> Response:
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": outcome.data}, status_code)


@router.get("/cash-accounts", summary="List the company's cash accounts", response_model=None)
@with_route_context("cash_accounts.list")
async def list_cash_accounts(request: Request, ctx: RouteContext) -> Response:
  """The canonical list of routable cash accounts (useCashAccounts, the reconciliation surfaces, the reference-data
  hooks). `enabled_only=true` keeps the enabled ones. Each row carries its bank connection's `{bank_name, status}`
  (null without one): Accounted's browser read embedded it (`bank_connection:bank_connections(bank_name, status)`)
  for the Konto cell and the brand marks; here the web reads this route instead."""
  enabled_only = request.query_params.get("enabled_only") == "true"
  accounts = await list_for_company(ctx.session, ctx.company_id, {"enabledOnly": enabled_only})
  connection_ids = list({a["bank_connection_id"] for a in accounts if a["bank_connection_id"] is not None})
  connections: dict[Any, dict[str, Any]] = {}
  if connection_ids:
    rows = await ctx.session.execute(
      text("SELECT id, bank_name, status FROM bank_connections WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))"),
      {"c": ctx.company_id, "ids": [str(i) for i in connection_ids]},
    )
    connections = {r.id: {"bank_name": r.bank_name, "status": r.status} for r in rows}
  return _json({"data": [{**a, "bank_connection": connections.get(a["bank_connection_id"])} for a in accounts]})


@router.post("/cash-accounts", summary="Create a manual bank account", response_model=None)
@with_route_context("cash_accounts.create", require_write=True)
async def create_cash_account(request: Request, ctx: RouteContext) -> Response:
  """Name, currency and the payee details customers pay to. Gets the next free 19xx ledger slot for its currency
  unless one is given. Owner/admin only: it becomes a printable payee. With kind 'card': a company card (företagskort)
  on a liability account (2480-2489, 2890, 2894, 2896, 2899), the suggested one unless given; also owner/admin only."""
  try:
    kind, body = split_create_cash_account_request(await validate_body(request, CreateCashAccountRequestSchema))
  except ValidationFailed as failed:
    return failed.response
  create = manage.create_card_account if kind == "card" else manage.create_cash_account
  return _answer(await create(_op_ctx(ctx), zod_output(body)), ctx, 201)


@router.get("/cash-accounts/payee-defaults", summary="Invoice payee accounts and defaults", response_model=None)
@with_route_context("cash_accounts.payee_defaults.list")
async def list_payee_defaults(ctx: RouteContext) -> Response:
  """The company's bank accounts together with which one an invoice in each currency prints as payee when the
  invoice does not choose."""
  try:
    async with ctx.session.begin_nested():
      state = await invoice_payee.load_invoice_payee_state(ctx.session, ctx.company_id)
  except Exception as e:
    ctx.log.error("invoice payee defaults load failed", error=repr(e))  # noqa: TRY400 - logged as the TS log.error did
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return _json({"data": state})


@router.put("/cash-accounts/payee-defaults", summary="Set the default payee account for a currency", response_model=None)
@with_route_context("cash_accounts.payee_defaults.set", require_write=True)
async def set_payee_default(request: Request, ctx: RouteContext) -> Response:
  """Set (or clear with null) the default payee account for one currency. Owner/admin only. The mirror trigger
  rewrites the legacy company_settings map from the chosen account."""
  try:
    body = zod_output(await validate_body(request, SetInvoicePayeeDefaultSchema))
  except ValidationFailed as failed:
    return failed.response
  return _answer(await manage.set_cash_account_payee_default(_op_ctx(ctx), body), ctx)


@router.get("/cash-accounts/ledger-suggestions", summary="Suggest ledger accounts from the books", response_model=None)
@with_route_context("cash_accounts.ledger_suggestions")
async def list_ledger_suggestions(request: Request, ctx: RouteContext) -> Response:
  """The connected bank accounts whose own bookkeeping says they belong on another 19xx ledger account (crm#1066), each
  with the evidence, the names, and the bank picker's own save request that would make the change. Read only.
  ?connection_id= keeps the suggestions that involve an account of that connection."""
  try:
    query = validate_query(request.query_params, LedgerSuggestionsQuerySchema)
  except ValidationFailed as failed:
    return failed.response
  result = await ledger_suggestions.load_ledger_suggestions(ctx.session, ctx.company_id, connection_id=query.connection_id)
  if not result.connection_found:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return _json({"data": {"suggestions": result.suggestions}})


def _not_found(ctx: RouteContext) -> Response:
  return operations.session_failure_response(OperationOutcome(ok=False, code="CASH_ACCOUNT_NOT_FOUND"), ctx.log, ctx.request_id)


@router.patch("/cash-accounts/{cash_account_id}", summary="Update a cash account", response_model=None)
@with_route_context("cash_accounts.update", require_write=True)
async def update_cash_account(request: Request, ctx: RouteContext, cash_account_id: str) -> Response:
  """Three independent concerns on one of the company's bank accounts: voucher_series (any writer role); the payee
  fields + invoice_payee + name (owner/admin); enabled (owner/admin; never a connection-held account (409), never the
  primary or one with unbooked transactions (400)). Ledger account and primary flag have their own guarded flows."""
  # A non-UUID id can never match a row: 404 before the body is read.
  if not is_uuid(cash_account_id):
    return _not_found(ctx)
  try:
    body = zod_output(await validate_body(request, UpdateCashAccountSchema))
  except ValidationFailed as failed:
    return failed.response
  return _answer(await manage.update_cash_account(_op_ctx(ctx), cash_account_id, body), ctx)


@router.delete("/cash-accounts/{cash_account_id}", summary="Remove a cash account", response_model=None)
@with_route_context("cash_accounts.remove", require_write=True)
async def remove_cash_account(request: Request, ctx: RouteContext, cash_account_id: str) -> Response:
  """Remove a bank account that never became bookkeeping, together with its unbooked transactions (#3130), all or
  nothing; a refusal names the reason in its own code (CASH_ACCOUNT_REMOVE_*, 409). Underlag attached to the rows
  stays in Arkiv. ?dry_run=true answers the same checks and what would go without writing. Owner/admin only."""
  try:
    query = validate_query(request.query_params, RemoveCashAccountQuerySchema)
  except ValidationFailed as failed:
    return failed.response
  if not is_uuid(cash_account_id):
    return _not_found(ctx)
  return _answer(await manage.remove_cash_account(_op_ctx(ctx), cash_account_id, dry_run=query.dry_run == "true"), ctx)


@router.post("/cash-accounts/{cash_account_id}/primary", summary="Make a cash account the primary", response_model=None)
@with_route_context("cash_accounts.make_primary", require_write=True)
async def make_primary(ctx: RouteContext, cash_account_id: str) -> Response:
  """An action, not a field: no body, eligibility is checked and the flag flips on two rows in one transaction
  (make_cash_account_primary). Owner/admin only. Only bookings made after the call follow the new primary."""
  return _answer(await manage.set_primary_cash_account(_op_ctx(ctx), cash_account_id), ctx)


@router.post("/cash-accounts/{cash_account_id}/archive", summary="Archive a cash account", response_model=None)
@with_route_context("cash_accounts.archive", require_write=True)
async def archive_cash_account(request: Request, ctx: RouteContext, cash_account_id: str) -> Response:
  """Turn off a bank account that removal must keep (its ledger holds the company's own history, or a row on it was
  booked), every row kept; a refusal names the reason in its own code (409). ?dry_run=true answers the same checks
  without writing. Owner/admin only."""
  try:
    query = validate_query(request.query_params, RemoveCashAccountQuerySchema)
  except ValidationFailed as failed:
    return failed.response
  if not is_uuid(cash_account_id):
    return _not_found(ctx)
  return _answer(await manage.archive_cash_account(_op_ctx(ctx), cash_account_id, dry_run=query.dry_run == "true"), ctx)
