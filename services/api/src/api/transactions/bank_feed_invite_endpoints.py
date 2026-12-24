"""The signatory link's routes (ports of src/app/api/koppla/[token]/**, banking.api.10): the firmatecknare connects the
bank from a link, without a Fortknox login.

  GET    /koppla/{token}/page                        what the page shows (the server half of app/koppla/[token]/page.tsx)
  GET    /koppla/{token}/banks                       the banks to connect
  GET    /koppla/{token}/banks/{bic}                 one bank
  POST   /koppla/{token}/connections                 start the consent
  GET    /koppla/{token}/connections/{id}            the connection
  DELETE /koppla/{token}/connections/{id}            abandon the attempt this link made
  POST   /koppla/{token}/connections/{id}/poll       ask how the signing stands
  POST   /koppla/{token}/connections/{id}/restart    a new signing attempt
  POST   /koppla/{token}/connections/{id}/select     choose the accounts; consumes the link
  POST   /koppla/{token}/connections/{id}/sync       fetch now
  GET    /koppla/{token}/verification                the payments verification (know your customer), when it was offered
  POST   /koppla/{token}/verification/start          start it

The token is the authentication (bank_feed_invite_route); the bank calls are the session routes' own service functions.
"""

from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.responses import Response

from api.common.invariants.uuid import is_uuid
from api.common.validate import ValidationFailed, validate_body
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.companies.entity_type import is_entity_type, uses_personnummer_as_org_number
from api.invoices.service import OperationOutcome
from api.transactions import bank_feed_door, bank_feed_request_return, bank_feed_service
from api.transactions.bank_feed_endpoints import KeepAlive, answer_outcome, is_bic
from api.transactions.bank_feed_invite_route import InviteRouteContext, typed_personal_number, with_invite_token
from api.transactions.bank_feed_invites import consume_invite, describe_invite
from api.transactions.bank_feed_return_url import BANK_CONNECT_SIGNATORY_TARGET
from api.transactions.bank_feed_schemas import (
  PollConsentSchema,
  SignatoryRestartConsentSchema,
  SignatorySelectAccountsSchema,
  SignatoryStartConsentSchema,
  SignatorySyncSchema,
  read_optional_body,
  selected_accounts,
)
from api.transactions.endpoints import router
from api.transactions.payments import order_availability


def _answer(outcome: OperationOutcome, ctx: InviteRouteContext) -> Response:
  return answer_outcome(outcome, ctx.log, ctx.request_id)


def _not_found(ctx: InviteRouteContext) -> Response:
  return _answer(OperationOutcome(ok=False, code="NOT_FOUND"), ctx)


@router.get("/koppla/{token}/page", summary="Get the page of a signatory link", response_model=None)
@with_invite_token("bank_feed.page", stage="open")
async def get_connect_invite_page(ctx: InviteRouteContext) -> Response:
  """`status` is the page's branch: `not_switched_on` (the company's door to Open Payments is closed) or `ok` with the
  company, who asked, the flow's mode, the bank the link names and the connection it replaces. A link that opens nothing
  is the token routes' 404."""
  door = await bank_feed_door.open_bank_feed_door(ctx.op)
  if not door["ok"]:
    return JSONResponse({"data": {"status": "not_switched_on"}})
  described = await describe_invite(ctx.session, ctx.invite)
  entity_type = (await ctx.session.execute(text("SELECT entity_type FROM companies WHERE id = :c"), {"c": ctx.op.company_id})).scalar_one_or_none()
  replaced = described.replaced
  return JSONResponse(
    {
      "data": {
        "status": "ok",
        "company_name": described.company_name,
        "requester": described.requester,
        "sole_trader": is_entity_type(entity_type) and uses_personnummer_as_org_number(entity_type),
        "mode": replaced["kind"] if replaced else "new",
        "bic": ctx.invite["bic"] if ctx.invite["bic"] is not None else (replaced or {}).get("bic"),
        "replace": {"connection_id": replaced["connection_id"], "bank_name": replaced["bank_name"]} if replaced else None,
        "offer_payments": ctx.invite["offer_payments"],
      }
    }
  )


@router.get("/koppla/{token}/banks", summary="List the banks to connect from a signatory link", response_model=None)
@with_invite_token("bank_feed.banks", stage="open")
async def list_link_banks(ctx: InviteRouteContext) -> Response:
  return _answer(await bank_feed_service.list_bank_feed_banks(ctx.op), ctx)


@router.get("/koppla/{token}/banks/{bic}", summary="Get a bank to connect from a signatory link", response_model=None)
@with_invite_token("bank_feed.bank", stage="open")
async def get_link_bank(ctx: InviteRouteContext, bic: str) -> Response:
  upper = bic.upper()
  if not is_bic(upper):
    return _answer(OperationOutcome(ok=False, code="VALIDATION_ERROR", details={"field": "bic", "reason": "malformed"}), ctx)
  return _answer(await bank_feed_service.get_bank_feed_bank_details(ctx.op, upper), ctx)


@router.post("/koppla/{token}/connections", summary="Start a bank consent from a signatory link", response_model=None)
@with_invite_token("bank_feed.start", stage="open")
async def start_link_connection(ctx: InviteRouteContext, token: str) -> Response:
  """As the session route, with the link's own replaced connection; a link that names a bank starts at that bank only."""
  blocked = await capabilities.require_capability(ctx.session, ctx.op.company_id, CAPABILITY.bank_sync)
  if blocked is not None:
    return blocked
  try:
    body = await validate_body(ctx.request, SignatoryStartConsentSchema)
  except ValidationFailed as failed:
    return failed.response
  if ctx.invite["bic"] and body.bic.upper() != ctx.invite["bic"].upper():
    return _answer(OperationOutcome(ok=False, code="VALIDATION_ERROR", details={"field": "bic", "reason": "link_names_another_bank"}), ctx)
  outcome = await bank_feed_service.start_bank_feed_consent(
    ctx.op,
    {
      "bic": body.bic,
      "affiliatedAspspId": body.affiliated_aspsp_id,
      "accountContext": body.account_context,
      "method": body.method,
      "replaceConnectionId": ctx.invite["replace_connection_id"],
      "returnTo": BANK_CONNECT_SIGNATORY_TARGET,
      "returnOrigin": await bank_feed_request_return.return_origin_for(ctx.request, ctx.session),
      "returnToken": token,
      "signer": ctx.signer(body.personal_number, body.psu_authoriser_id),
    },
  )
  return _answer(outcome, ctx)


@router.get("/koppla/{token}/connections/{connection_id}", summary="Get the bank connection of a signatory link", response_model=None)
@with_invite_token("bank_feed.connection", stage="follow_up")
async def get_link_connection(ctx: InviteRouteContext, connection_id: str) -> Response:
  if not is_uuid(connection_id):
    return _not_found(ctx)
  return _answer(await bank_feed_service.get_bank_feed_connection(ctx.op, connection_id), ctx)


@router.delete("/koppla/{token}/connections/{connection_id}", summary="Abandon a bank consent from a signatory link", response_model=None)
@with_invite_token("bank_feed.disconnect", stage="open")
async def abandon_link_connection(ctx: InviteRouteContext, connection_id: str) -> Response:
  """Only an attempt that never became a connection: a link must not disconnect a bank the company uses."""
  if not is_uuid(connection_id):
    return _not_found(ctx)
  status = (
    await ctx.session.execute(
      text("SELECT status FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": connection_id, "c": ctx.op.company_id}
    )
  ).scalar_one_or_none()
  if status not in ("pending", "pending_selection"):
    return _not_found(ctx)
  return _answer(await bank_feed_service.disconnect_bank_feed_connection(ctx.op, connection_id), ctx)


@router.post("/koppla/{token}/connections/{connection_id}/poll", summary="Poll the signing from a signatory link", response_model=None)
@with_invite_token("bank_feed.poll", stage="follow_up", limiter="poll")
async def poll_link_connection(ctx: InviteRouteContext, connection_id: str) -> Response:
  if not is_uuid(connection_id):
    return _not_found(ctx)
  body = await read_optional_body(ctx.request, PollConsentSchema)
  personal_number = typed_personal_number(body.personal_number)
  if not personal_number:
    return ctx.signer_required()
  signer = ctx.signer(personal_number, body.psu_authoriser_id)
  return _answer(await bank_feed_service.poll_bank_feed_consent(ctx.op, {"connectionId": connection_id, "signer": signer}), ctx)


@router.post("/koppla/{token}/connections/{connection_id}/restart", summary="Restart the signing from a signatory link", response_model=None)
@with_invite_token("bank_feed.restart", stage="follow_up")
async def restart_link_connection(ctx: InviteRouteContext, token: str, connection_id: str) -> Response:
  if not is_uuid(connection_id):
    return _not_found(ctx)
  body = await read_optional_body(ctx.request, SignatoryRestartConsentSchema)
  personal_number = typed_personal_number(body.personal_number)
  if not personal_number:
    return ctx.signer_required()
  outcome = await bank_feed_service.restart_bank_feed_consent(
    ctx.op,
    {
      "connectionId": connection_id,
      "method": body.method,
      "returnTo": BANK_CONNECT_SIGNATORY_TARGET,
      "returnOrigin": await bank_feed_request_return.return_origin_for(ctx.request, ctx.session),
      "returnToken": token,
      "signer": ctx.signer(personal_number, body.psu_authoriser_id),
    },
  )
  return _answer(outcome, ctx)


@router.post("/koppla/{token}/connections/{connection_id}/select", summary="Choose the accounts from a signatory link", response_model=None)
@with_invite_token("bank_feed.select", stage="open")
async def select_link_accounts(ctx: InviteRouteContext, token: str, connection_id: str) -> Response:
  """The first import starts inside this request and finishes after the response, as on the session route. The link is
  consumed: it has made its connection."""
  if not is_uuid(connection_id):
    return _not_found(ctx)
  blocked = await capabilities.require_capability(ctx.session, ctx.op.company_id, CAPABILITY.bank_sync)
  if blocked is not None:
    return blocked
  try:
    body = await validate_body(ctx.request, SignatorySelectAccountsSchema)
  except ValidationFailed as failed:
    return failed.response
  keep_alive = KeepAlive()
  outcome = await bank_feed_service.select_bank_feed_accounts(
    ctx.op,
    {
      "connectionId": connection_id,
      "accounts": selected_accounts(body.accounts),
      "method": body.method,
      "returnTo": BANK_CONNECT_SIGNATORY_TARGET,
      "returnOrigin": await bank_feed_request_return.return_origin_for(ctx.request, ctx.session),
      "returnToken": token,
      "signer": ctx.signer(body.personal_number),
      "keepAlive": keep_alive,
    },
  )
  if outcome.ok and not outcome.dry_run:
    try:
      async with ctx.session.begin_nested():
        await consume_invite(ctx.session, ctx.invite["id"], connection_id)
    except Exception as e:
      # The selection stands; a link that stays open a little longer is the lesser harm.
      ctx.log.warning("signatory link not marked consumed", message=str(e))
  return keep_alive.attach(_answer(outcome, ctx))


@router.post("/koppla/{token}/connections/{connection_id}/sync", summary="Fetch bank transactions from a signatory link", response_model=None)
@with_invite_token("bank_feed.sync", stage="follow_up")
async def sync_link_connection(ctx: InviteRouteContext, connection_id: str) -> Response:
  if not is_uuid(connection_id):
    return _not_found(ctx)
  blocked = await capabilities.require_capability(ctx.session, ctx.op.company_id, CAPABILITY.bank_sync)
  if blocked is not None:
    return blocked
  body = await read_optional_body(ctx.request, SignatorySyncSchema)
  personal_number = typed_personal_number(body.personal_number)
  if not personal_number:
    return ctx.signer_required()
  return _answer(await bank_feed_service.sync_bank_feed_connection(ctx.op, {"connectionId": connection_id, "signer": ctx.signer(personal_number)}), ctx)


def _not_offered(ctx: InviteRouteContext) -> Response:
  return _answer(OperationOutcome(ok=False, code="PAYMENTS_UNAVAILABLE", details={"reason": "not_offered"}), ctx)


@router.get("/koppla/{token}/verification", summary="Get the payments verification from a signatory link", response_model=None)
@with_invite_token("payments.verification_status", stage="follow_up")
async def get_link_verification(ctx: InviteRouteContext) -> Response:
  """Only when the sender offered payments. ?refresh=1 asks the provider again."""
  if not ctx.invite["offer_payments"]:
    return _not_offered(ctx)
  refresh = ctx.request.query_params.getlist("refresh")[:1] == ["1"]
  return _answer(await order_availability.get_company_payment_verification(ctx.op, refresh=refresh), ctx)


@router.post("/koppla/{token}/verification/start", summary="Start the payments verification from a signatory link", response_model=None)
@with_invite_token("payments.verification_start", stage="follow_up")
async def start_link_verification(ctx: InviteRouteContext) -> Response:
  if not ctx.invite["offer_payments"]:
    return _not_offered(ctx)
  return _answer(await order_availability.start_company_payment_verification(ctx.op), ctx)
