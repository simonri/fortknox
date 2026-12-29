"""BankID document signing over HTTP (ports of src/app/api/{signing-requests,signing,signera,verifiera}/**/route.ts): the
company's signing requests, the signer's two doors, and the public check of a signed copy."""

from uuid import uuid4

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.errors import error_response, error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.token_rate_limit import create_token_rate_limiter
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import safe_parse, zod_output
from api.corporate.http import data_response, outcome_response, read_body, refusal
from api.corporate.session import operation_context
from api.postgres import DBSession
from api.signing import ceremony_routes, requests, seal, verify
from api.signing.route import end_user_ip, with_member_signer, with_signer_token
from api.signing.schemas import SigningRequestCreateBody, SigningRequestListQuery, VerifyBody
from api.transactions.search_params import search_param

router = APIRouter(tags=["signing"])

# 30 checks per address per 10 minutes: a person checks a few files, a scraper guessing hashes learns nothing anyway (a hash
# finds only its file). Process-local, like the signing link's limiters.
verify_limiter = create_token_rate_limiter(max=30, window_ms=10 * 60_000)


@router.get("/signing-requests", summary="The company's signing requests, newest first", response_model=None)
@with_route_context("signing_requests.list")
async def list_signing_requests(request: Request, ctx: RouteContext) -> Response:
  """?document_id, ?annual_report_version_id (the board's signatures on one locked årsredovisning version), ?status. Filters
  that do not parse are ignored."""
  names = ("document_id", "annual_report_version_id", "status")
  parsed = safe_parse(SigningRequestListQuery, {name: value for name in names if (value := search_param(request, name)) is not None})
  filters = zod_output(parsed.data) if parsed.success else {}
  return data_response(await requests.list_signing_requests(operation_context(ctx), **filters))


@router.post("/signing-requests", summary="Send an archived PDF for BankID signing", status_code=201, response_model=None)
@with_route_context("signing_requests.create", require_write=True)
async def create_signing_request(request: Request, ctx: RouteContext) -> Response:
  """Each signer with an address gets a mail with their own link; the answer carries the link only for a signer no mail
  reached (the URL is the credential)."""
  body = await read_body(request, SigningRequestCreateBody)
  if isinstance(body, Response):
    return body
  signers: list[requests.SignerInput] = [
    {
      "name": s["name"],
      "email": s.get("email"),
      "role_label": s.get("role_label"),
      "user_id": s.get("user_id"),
      "personal_number": s.get("personal_number"),
      "annual_report_signature_id": None,
    }
    for s in body["signers"]
  ]
  input_: requests.CreateSigningRequestInput = {
    "document_id": body["document_id"],
    "title": body["title"],
    "message": body.get("message"),
    "expires_in_days": body.get("expires_in_days"),
    "send_email": body.get("send_email"),
    "created_via": "app",
    "signers": signers,
    "annual_report_version_id": None,
  }
  return outcome_response(await requests.create_signing_request(operation_context(ctx), input_), ctx, status_code=201)


@router.get("/signing-requests/{signing_request_id}", summary="One signing request with every signer's status", response_model=None)
@with_route_context("signing_requests.get")
async def get_signing_request(ctx: RouteContext, signing_request_id: str) -> Response:
  """Once completed, with the signed PDF and the evidence package. A completed request whose seal never landed is sealed again
  here."""
  if not is_uuid(signing_request_id):
    return refusal(ctx, "SIGNING_REQUEST_NOT_FOUND")
  op = operation_context(ctx)
  outcome = await requests.get_signing_request(op, signing_request_id)
  if not outcome.ok or outcome.dry_run:
    return outcome_response(outcome, ctx)
  view = outcome.data
  if view["state"] == "completed" and not (view["signed_document_id"] and view["evidence_document_id"]):
    unsealed = {
      "id": view["signing_request_id"],
      "status": "completed",
      "completed_at": view["completed_at"],
      "signed_document_id": view["signed_document_id"],
      "evidence_document_id": view["evidence_document_id"],
    }
    await seal.ensure_sealed(ctx.session, unsealed, ctx.log)
    reread = await requests.get_signing_request(op, signing_request_id)
    if reread.ok and not reread.dry_run:
      return data_response(reread.data)
  return data_response(view)


@router.post("/signing-requests/{signing_request_id}/cancel", summary="Stop an open signing request", response_model=None)
@with_route_context("signing_requests.cancel", require_write=True)
async def cancel_signing_request(ctx: RouteContext, signing_request_id: str) -> Response:
  """Its links stop working; signatures already made stay. The sender, an owner or an admin."""
  if not is_uuid(signing_request_id):
    return refusal(ctx, "SIGNING_REQUEST_NOT_FOUND")
  return outcome_response(await requests.cancel_signing_request(operation_context(ctx), signing_request_id), ctx)


@router.post("/signing-requests/{signing_request_id}/signers/{signer_id}/remind", summary="Mail a pending signer again", response_model=None)
@with_route_context("signing_requests.remind", require_write=True)
async def remind_signer(ctx: RouteContext, signing_request_id: str, signer_id: str) -> Response:
  """Once a day at most. The reminder carries a new link and the old one stops working; the answer carries the new link only
  when no mail went out."""
  if not is_uuid(signing_request_id) or not is_uuid(signer_id):
    return refusal(ctx, "SIGNING_SIGNER_NOT_FOUND")
  return outcome_response(await requests.remind_signer(operation_context(ctx), signing_request_id, signer_id), ctx)


@router.get("/signing/availability", summary="What the active company may do with BankID signing", response_model=None)
@with_route_context("signing.availability")
async def get_signing_availability(ctx: RouteContext) -> Response:
  """`offered`: the feature exists for it; `available`: it may send documents; `arsredovisning`: it may send a locked
  årsredovisning to its board. Reading existing requests and their signed copies never depends on it."""
  data = await requests.signing_availability(ctx.session, ctx.company_id)
  return JSONResponse({"data": data}, headers={"Cache-Control": "no-store"})


# The signer's side: the same bodies behind the mailed link and behind the member's login.
for _method, _path, _name, _respond, _summary in (
  ("GET", "", "describe", ceremony_routes.respond_describe, "What the signer's page shows"),
  ("GET", "/document", "document", ceremony_routes.respond_document, "The PDF being signed, or its signed copy"),
  ("POST", "/start", "start", ceremony_routes.respond_start, "Start a BankID signing"),
  ("POST", "/poll", "poll", ceremony_routes.respond_poll, "Where the signer's BankID stands"),
  ("POST", "/cancel", "cancel_session", ceremony_routes.respond_cancel, "Stop the BankID signing in progress"),
  ("POST", "/decline", "decline", ceremony_routes.respond_decline, "Decline to sign"),
):
  _budget = "poll" if _name == "poll" else "general"
  router.add_api_route(
    f"/signera/{{token}}{_path}",
    with_signer_token(f"signing.{_name}", limiter=_budget)(_respond),
    methods=[_method],
    name=f"signing_link_{_name}",
    summary=f"{_summary} (signing link)",
    response_model=None,
  )
  router.add_api_route(
    f"/signing/me/{{signer_id}}{_path}",
    with_member_signer(f"signing.member_{_name}", limiter=_budget)(_respond),
    methods=[_method],
    name=f"member_signer_{_name}",
    summary=f"{_summary} (logged-in signer)",
    response_model=None,
  )

router.add_api_route(
  "/signing/me/{signer_id}/page",
  with_member_signer("signing.member_page")(ceremony_routes.respond_member_page),
  methods=["GET"],
  name="member_signer_page",
  summary="What the signing page of a logged-in signer opens on",
  response_model=None,
)


@router.post("/verifiera", summary="Whether a file is a copy signed here", response_model=None)
async def verify_signed_copy(request: Request, session: DBSession) -> Response:
  """Public, no account: the page hashes the file in the browser and sends only the SHA-256. Answers {found: false} or what the
  copy's own Signeringsbevis page prints."""
  request_id = str(uuid4())
  log = structlog.get_logger("verifiera").bind(requestId=request_id, operation="signing.verify")
  try:
    if not verify_limiter.allow(f"ip:{end_user_ip(request)}"):
      return error_response_from_code("RATE_LIMITED", log, request_id=request_id, reason="verify over its budget")
    body = await validate_body(request, VerifyBody)
    found = await verify.verify_signed_file(session, body.sha256)
    log.info("signed file checked", found=found is not None)
    return JSONResponse({"data": {"found": True, **found} if found else {"found": False}}, headers={"Cache-Control": "no-store"})
  except ValidationFailed as e:
    return e.response
  except Exception as e:
    return error_response(e, log, request_id=request_id)
