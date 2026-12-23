"""Koppla banken through Open Payments (ports of src/app/api/bank/open-payments/**, bank/connections/[id]/ledgers and
bank/return, banking.api.10):

  GET    /bank/open-payments/banks                       the banks this company can connect (available: false when closed)
  GET    /bank/open-payments/banks/{bic}                 one bank
  GET    /bank/open-payments/connections                 the company's Open Payments connections
  POST   /bank/open-payments/connections                 start a consent
  GET    /bank/open-payments/connections/{id}            one connection
  DELETE /bank/open-payments/connections/{id}            disconnect it
  POST   /bank/open-payments/connections/{id}/poll       ask how the signing stands
  POST   /bank/open-payments/connections/{id}/restart    a new signing attempt
  POST   /bank/open-payments/connections/{id}/select     choose the accounts; the first import starts
  POST   /bank/open-payments/connections/{id}/sync       fetch now
  POST   /bank/open-payments/invites                     send the firmatecknare a link (owner/admin)
  GET    /bank/open-payments/switch-progress             the switch campaign's counter
  PATCH  /bank/connections/{id}/ledgers                  the bank ledger each synced account books on
  GET    /bank/return                                    a bank's redirect return, forwarded to the page it belongs to

The service functions (bank_feed_service) are shared with the signatory link (bank_feed_invite_endpoints), the v1
operations and the MCP tools. The three crons are actors (api.transactions.jobs).
"""

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.background import BackgroundTasks
from starlette.responses import Response

from api.agent import service as operations
from api.auth import service as auth_service
from api.cash_accounts import ledger_change
from api.common.api_schemas.settings import ChangeBankLedgersQuerySchema, ChangeBankLedgersSchema
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.whatwg_url import url_href, url_origin, url_pathname, url_search
from api.common.zod import compile_js_regex, zod_output
from api.companies import capabilities, trusted_origin
from api.companies.entitlement_keys import CAPABILITY
from api.invoices.service import OperationOutcome
from api.postgres import DBSession
from api.transactions import bank_feed_door, bank_feed_invites, bank_feed_request_return, bank_feed_service, bank_feed_switch_campaign
from api.transactions.bank_feed_schemas import (
  BIC_PATTERN,
  InviteSchema,
  PollConsentSchema,
  RestartConsentSchema,
  SelectAccountsSchema,
  StartConsentSchema,
  read_optional_body,
  selected_accounts,
)
from api.transactions.bank_return_bounce import RETURN_BOUNCE_TARGET_PARAM, is_return_bounce_target
from api.transactions.endpoints import router
from api.transactions.operation_context import OperationContext
from api.transactions.payments.order_request_signer import signer_from_request
from api.transactions.search_params import search_param

_BIC = compile_js_regex(BIC_PATTERN)


def is_bic(value: str) -> bool:
  return _BIC.search(value) is not None


def answer_outcome(outcome: OperationOutcome, log: Any, request_id: str) -> Response:
  """The route answer of an operation: the failure envelope, a dry run's preview or the data."""
  if not outcome.ok:
    return operations.session_failure_response(outcome, log, request_id)
  return JSONResponse(jsonable_encoder({"data": outcome.preview if outcome.dry_run else outcome.data}))


class KeepAlive:
  """`after(() => work.catch(() => {}))`: work that outlives the answer. The service hands over a coroutine function;
  `attach` runs what was collected once the response is sent, each failure swallowed as in the TS."""

  def __init__(self) -> None:
    self.tasks = BackgroundTasks()

  def __call__(self, work: Callable[[], Awaitable[Any]]) -> None:
    async def run() -> None:
      try:
        await work()
      except Exception:
        pass

    self.tasks.add_task(run)

  def attach(self, response: Response) -> Response:
    if self.tasks.tasks:
      response.background = self.tasks
    return response


def _op(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _answer(outcome: OperationOutcome, ctx: RouteContext) -> Response:
  return answer_outcome(outcome, ctx.log, ctx.request_id)


@router.get("/bank/open-payments/banks", summary="List the banks to connect", response_model=None)
@with_route_context("bank_feed.banks")
async def list_banks(ctx: RouteContext) -> Response:
  """Pages ask this on load to choose which bank entry points to show, so a closed door is an answer (200, available:
  false with the reason), not a refusal."""
  outcome = await bank_feed_service.list_bank_feed_banks(_op(ctx))
  if not outcome.ok and outcome.code == "OPEN_BANKING_NOT_AVAILABLE":
    reason = outcome.details.get("reason") if isinstance(outcome.details, dict) else None
    return JSONResponse({"data": {"available": False, "banks": [], "reason": reason}})
  return _answer(outcome, ctx)


@router.get("/bank/open-payments/banks/{bic}", summary="Get a bank to connect", response_model=None)
@with_route_context("bank_feed.bank")
async def get_bank(ctx: RouteContext, bic: str) -> Response:
  upper = bic.upper()
  if not is_bic(upper):
    return _answer(OperationOutcome(ok=False, code="VALIDATION_ERROR", details={"field": "bic", "reason": "malformed"}), ctx)
  return _answer(await bank_feed_service.get_bank_feed_bank_details(_op(ctx), upper), ctx)


@router.get("/bank/open-payments/connections", summary="List the Open Payments bank connections", response_model=None)
@with_route_context("bank_feed.overview")
async def list_connections(ctx: RouteContext) -> Response:
  return _answer(await bank_feed_service.get_bank_feed_overview(_op(ctx)), ctx)


@router.post("/bank/open-payments/connections", summary="Start a bank consent", response_model=None)
@with_route_context("bank_feed.start", require_write=True)
async def start_connection(request: Request, ctx: RouteContext) -> Response:
  """Create the consent at the bank and start its signing: BankID in our screen (same_device, qr) or on the bank's own
  page (redirect). With replace_connection_id the new connection takes over from that one at account selection."""
  blocked = await capabilities.require_capability(ctx.session, ctx.company_id, CAPABILITY.bank_sync)
  if blocked is not None:
    return blocked
  try:
    body = await validate_body(request, StartConsentSchema)
  except ValidationFailed as failed:
    return failed.response
  outcome = await bank_feed_service.start_bank_feed_consent(
    _op(ctx),
    {
      "bic": body.bic,
      "affiliatedAspspId": body.affiliated_aspsp_id,
      "accountContext": body.account_context,
      "method": body.method,
      "replaceConnectionId": body.replace_connection_id,
      "returnTo": body.return_to,
      "returnOrigin": await bank_feed_request_return.return_origin_for(request, ctx.session) if body.return_to else None,
      "signer": signer_from_request(request, body.personal_number, body.psu_authoriser_id),
    },
  )
  return _answer(outcome, ctx)


@router.get("/bank/open-payments/connections/{connection_id}", summary="Get an Open Payments bank connection", response_model=None)
@with_route_context("bank_feed.connection")
async def get_connection(ctx: RouteContext, connection_id: str) -> Response:
  return _answer(await bank_feed_service.get_bank_feed_connection(_op(ctx), connection_id), ctx)


@router.delete("/bank/open-payments/connections/{connection_id}", summary="Disconnect an Open Payments bank connection", response_model=None)
@with_route_context("bank_feed.disconnect", require_write=True)
async def disconnect_connection(ctx: RouteContext, connection_id: str) -> Response:
  return _answer(await bank_feed_service.disconnect_bank_feed_connection(_op(ctx), connection_id), ctx)


@router.post("/bank/open-payments/connections/{connection_id}/poll", summary="Poll the signing of a bank consent", response_model=None)
@with_route_context("bank_feed.poll", require_write=True)
async def poll_connection(request: Request, ctx: RouteContext, connection_id: str) -> Response:
  """The body is optional and a malformed one is read as none. A refusal from the bank is a 4xx, so the poll ends; a bank
  that does not answer is a 5xx, and the poll asks again."""
  body = await read_optional_body(request, PollConsentSchema)
  signer = signer_from_request(request, body.personal_number, body.psu_authoriser_id)
  return _answer(await bank_feed_service.poll_bank_feed_consent(_op(ctx), {"connectionId": connection_id, "signer": signer}), ctx)


@router.post("/bank/open-payments/connections/{connection_id}/restart", summary="Restart the signing of a bank consent", response_model=None)
@with_route_context("bank_feed.restart", require_write=True)
async def restart_connection(request: Request, ctx: RouteContext, connection_id: str) -> Response:
  """The body is optional and a malformed one is read as none."""
  body = await read_optional_body(request, RestartConsentSchema)
  outcome = await bank_feed_service.restart_bank_feed_consent(
    _op(ctx),
    {
      "connectionId": connection_id,
      "method": body.method,
      "returnTo": body.return_to,
      "returnOrigin": await bank_feed_request_return.return_origin_for(request, ctx.session),
      "signer": signer_from_request(request, body.personal_number, body.psu_authoriser_id),
    },
  )
  return _answer(outcome, ctx)


@router.post("/bank/open-payments/connections/{connection_id}/select", summary="Choose the accounts of a bank connection", response_model=None)
@with_route_context("bank_feed.select", require_write=True)
async def select_accounts(request: Request, ctx: RouteContext, connection_id: str) -> Response:
  """The first import starts inside this request (the extended history the bank serves right after the consent); the
  answer comes after a short wait and the import finishes after the response."""
  blocked = await capabilities.require_capability(ctx.session, ctx.company_id, CAPABILITY.bank_sync)
  if blocked is not None:
    return blocked
  try:
    body = await validate_body(request, SelectAccountsSchema)
  except ValidationFailed as failed:
    return failed.response
  keep_alive = KeepAlive()
  outcome = await bank_feed_service.select_bank_feed_accounts(
    _op(ctx),
    {
      "connectionId": connection_id,
      "accounts": selected_accounts(body.accounts),
      "method": body.method,
      "returnTo": body.return_to,
      "returnOrigin": await bank_feed_request_return.return_origin_for(request, ctx.session) if body.return_to else None,
      "signer": signer_from_request(request, body.personal_number),
      "keepAlive": keep_alive,
    },
  )
  return keep_alive.attach(_answer(outcome, ctx))


@router.post("/bank/open-payments/connections/{connection_id}/sync", summary="Fetch bank transactions now", response_model=None)
@with_route_context("bank_feed.sync", require_write=True)
async def sync_connection(request: Request, ctx: RouteContext, connection_id: str) -> Response:
  blocked = await capabilities.require_capability(ctx.session, ctx.company_id, CAPABILITY.bank_sync)
  if blocked is not None:
    return blocked
  signer = signer_from_request(request, None)
  return _answer(await bank_feed_service.sync_bank_feed_connection(_op(ctx), {"connectionId": connection_id, "signer": signer}), ctx)


@router.post("/bank/open-payments/invites", summary="Create a signatory link for a bank consent", response_model=None)
@with_route_context("bank_feed.invite", require_admin=True)
async def create_invite(request: Request, ctx: RouteContext) -> Response:
  """A signed link, valid 7 days, that lets the firmatecknare run the consent without a login; mailed when
  recipient_email is given. The URL is answered once and never stored. Owner/admin only."""
  op = _op(ctx)
  # A link into a closed door is a dead end for the firmatecknare: the same door as every other entry point, answered
  # before anything is stored.
  door = await bank_feed_door.open_bank_feed_door(op)
  if not door["ok"]:
    return _answer(OperationOutcome(ok=False, code="OPEN_BANKING_NOT_AVAILABLE", details={"reason": door["reason"]}), ctx)
  try:
    body = await validate_body(request, InviteSchema)
  except ValidationFailed as failed:
    return failed.response
  outcome = await bank_feed_invites.issue_signatory_link(
    op,
    {
      "bic": body.bic,
      "replaceConnectionId": body.replace_connection_id,
      "offerPayments": body.offer_payments,
      "recipientEmail": body.recipient_email,
      "bankName": body.bank_name,
    },
    # require_admin already asked the admin predicate.
    check_admin=False,
  )
  return _answer(outcome, ctx)


@router.get("/bank/open-payments/switch-progress", summary="Get the bank switch campaign's progress", response_model=None)
@with_route_context("bank_feed.switch_progress")
async def switch_progress(ctx: RouteContext) -> Response:
  """The campaign and where this company stands; owners and admins also get the totals across companies."""
  admin = ctx.role in ("owner", "admin") if ctx.role else await auth_service.is_company_admin(ctx.session, ctx.company_id)
  data = await bank_feed_switch_campaign.get_bank_switch_progress(ctx.session, ctx.company_id, totals=admin)
  if admin and data["campaign"]["on"] and not data["totals"]:
    ctx.log.warning("bank switch totals unavailable")
  return JSONResponse(jsonable_encoder({"data": data}))


@router.patch("/bank/connections/{connection_id}/ledgers", summary="Change the ledger accounts of a bank connection", response_model=None)
@with_route_context("bank_connections.ledgers", require_write=True)
async def change_ledgers(request: Request, ctx: RouteContext, connection_id: str) -> Response:
  """The bank ledger (19xx) each named synced account books on from now on, for a connection of either aggregator.
  ?dry_run=true answers the moves without writing."""
  try:
    query = validate_query(request.query_params, ChangeBankLedgersQuerySchema)
    # A non-UUID id can never match a row: 404 before the body is read.
    if not is_uuid(connection_id):
      return _answer(OperationOutcome(ok=False, code="NOT_FOUND"), ctx)
    body = await validate_body(request, ChangeBankLedgersSchema)
  except ValidationFailed as failed:
    return failed.response
  accounts = zod_output(body)["accounts"]
  return _answer(await ledger_change.change_bank_account_ledgers(_op(ctx), connection_id, accounts, dry_run=query.dry_run == "true"), ctx)


@router.get("/bank/return", summary="Forward a bank's redirect return", response_model=None)
async def bank_return(request: Request, session: DBSession) -> Response:
  """The hop bank_return_bounce names: a person who signed on the bank's own page comes to the canonical origin, and goes
  on to the page the signing started from with the bank's parameters. No session is read (the browser may have none on
  this origin): a target that is no trusted origin or no signing page answers the canonical home."""
  fallback = RedirectResponse(f"{trusted_origin.get_canonical_app_origin()}/", status_code=303)
  target = url_href(search_param(request, RETURN_BOUNCE_TARGET_PARAM) or "")
  origin = url_origin(target) if target is not None else None
  if target is None or origin is None:
    return fallback
  trusted = await trusted_origin.resolve_trusted_app_origin(origin.split("://", 1)[1], on_lookup_failure="canonical", session=session)
  if trusted != origin or not is_return_bounce_target(url_pathname(target) or ""):
    return fallback
  added = [(name, value) for name, value in request.query_params.multi_items() if name != RETURN_BOUNCE_TARGET_PARAM]
  if added:
    base, _, fragment = target.partition("#")
    params = parse_qsl((url_search(target) or "").removeprefix("?"), keep_blank_values=True)
    for name, value in added:
      # URLSearchParams.set: the first of that name takes the value, the others go.
      at = next((i for i, (n, _) in enumerate(params) if n == name), len(params))
      params = [*[p for p in params[:at] if p[0] != name], (name, value), *[p for p in params[at + 1 :] if p[0] != name]]
    target = f"{base.partition('?')[0]}?{urlencode(params)}{'#' + fragment if fragment else ''}"
  return RedirectResponse(target, status_code=303)
