"""The signer's route bodies (port of src/lib/signing/ceremony-routes.ts, ported early by corporate.api.01), shared by the token
door (/signera/{token}) and the member door (/signing/me/{signer_id}) so both answer the same."""

from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent.service import session_failure_response
from api.bookkeeping import storage_key
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.content_disposition import content_disposition
from api.common.errors import error_response_from_code
from api.common.validate import ValidationFailed, validate_body
from api.signing import ceremony, repository
from api.signing.route import SignerRouteContext, end_user_ip
from api.signing.schemas import SigningDeclineBody
from api.transactions.search_params import search_param

_NO_STORE = {"Cache-Control": "private, no-store"}


def _answer(outcome: OperationOutcome, ctx: SignerRouteContext) -> Response:
  if not outcome.ok:
    response: Response = session_failure_response(outcome, ctx.log, ctx.request_id)
    return response
  return JSONResponse({"data": outcome.preview if outcome.dry_run else outcome.data}, headers=_NO_STORE)


async def respond_describe(ctx: SignerRouteContext) -> Response:
  """What the signer's page shows: the document's title and fingerprint, who asks, the message, everyone asked to sign and
  where each stands. No addresses, no personnummer."""
  return JSONResponse({"data": await ceremony.describe_for_signer(ctx.scope)}, headers=_NO_STORE)


async def respond_member_page(ctx: SignerRouteContext) -> Response:
  """The read of src/app/(dashboard)/signering/[signerId]/page.tsx: respond_describe's answer, and for the board's
  årsredovisning the fiscal year whose workspace comes next (the page builds the link and its text)."""
  signing = ctx.scope.request
  version_id = signing["annual_report_version_id"]
  version = await repository.annual_report_version(ctx.scope.session, signing["company_id"], version_id) if version_id else None
  data = {"initial": await ceremony.describe_for_signer(ctx.scope), "fiscal_period_id": version["fiscal_period_id"] if version else None}
  return JSONResponse({"data": data}, headers=_NO_STORE)


async def respond_document(ctx: SignerRouteContext) -> Response:
  """The PDF being signed, inline, only the request's own document. With ?copy=signed, once everyone has signed, the signed
  copy instead (the one every signer was mailed); never the evidence package."""
  signing = ctx.scope.request
  wants_signed_copy = search_param(ctx.request, "copy") == "signed"
  if wants_signed_copy and not (signing["status"] == "completed" and signing["signed_document_id"]):
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason="signed copy not sealed")
  document_id = signing["signed_document_id"] if wants_signed_copy else signing["document_id"]
  row = await repository.document_file(ctx.scope.session, signing["company_id"], document_id)
  if row is None:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason="signing document missing")
  # Only a key inside the request's company is read (storage_key).
  stored = await storage_key.download_document_object(row["storage_path"], signing["company_id"])
  if stored.error is not None or stored.data is None:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason="signing document not downloadable")
  headers = {
    "Content-Disposition": content_disposition("attachment" if wants_signed_copy else "inline", row["file_name"]),
    **_NO_STORE,
    "X-Content-Type-Options": "nosniff",
  }
  return Response(stored.data, media_type="application/pdf", headers=headers)


async def respond_start(ctx: SignerRouteContext) -> Response:
  """Start a BankID signing for this signer (a running one is cancelled first). Answers the QR and same-device tokens; each
  start is a billable TIC session, so a short cooldown applies."""
  return _answer(await ceremony.start_signature(ctx.scope, end_user_ip=end_user_ip(ctx.request), user_agent=ctx.request.headers.get("user-agent")), ctx)


async def respond_poll(ctx: SignerRouteContext) -> Response:
  """Where the signer's BankID stands, once a second while it runs. The poll that sees it complete records the signature, and
  the one that records the last signature seals the request."""
  return _answer(await ceremony.poll_signature(ctx.scope), ctx)


async def respond_cancel(ctx: SignerRouteContext) -> Response:
  """Stop the BankID signing in progress; a new one can start."""
  return _answer(await ceremony.cancel_signature_session(ctx.scope), ctx)


async def respond_decline(ctx: SignerRouteContext) -> Response:
  """The signer declines, with an optional reason; the request closes."""
  try:
    body = await validate_body(ctx.request, SigningDeclineBody)
  except ValidationFailed as e:
    return e.response
  return _answer(await ceremony.decline_signature(ctx.scope, reason=body.reason), ctx)
