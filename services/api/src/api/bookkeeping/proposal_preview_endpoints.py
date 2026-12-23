"""POST /bookkeeping/proposal-preview (port of src/app/api/bookkeeping/proposal-preview/route.ts)."""

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping import proposal_preview
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_value
from api.common.api_schemas.banking import ProposalPreviewSchema
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output


@router.post("/bookkeeping/proposal-preview", summary="The verifikat lines a booking proposal posts", response_model=None)
@with_route_context("bookkeeping.proposal_preview")
async def preview_proposal(request: Request, ctx: RouteContext) -> Response:
  """Built by the code that posts them. Read-only: a POST only because the proposal travels as a body."""
  try:
    body = await validate_body(request, ProposalPreviewSchema, log=ctx.log, operation="bookkeeping.proposal_preview")
  except ValidationFailed as e:
    return e.response
  outcome = await proposal_preview.preview_proposal_lines(ctx.session, ctx.company_id, ctx.log, zod_output(body))
  if not outcome["ok"]:
    # Both locales or neither (error_response_from_code's contract).
    message = outcome.get("message") or {}
    both = bool(message.get("en"))
    return error_response_from_code(
      outcome["code"],
      ctx.log,
      request_id=ctx.request_id,
      details=outcome.get("details", UNDEFINED),
      message_sv=message["sv"] if both else None,
      message_en=message["en"] if both else None,
    )
  return JSONResponse({"data": {"lines": pg_value(outcome["lines"])}})
