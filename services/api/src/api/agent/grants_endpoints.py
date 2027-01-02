# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""The company's rules for automatic booking (ports of src/app/api/grants/**):

POST /grants/{id}/revoke  stage revoke_grant and answer the staged operation's id; the app then approves it through POST
                          /pending-operations/{id}/commit, where revoke_company_grant re-checks that the approver is an owner or admin and
                          answers the postings the grant let through. A member who is neither leaves it in /pending for one who is.
POST /grants/pause        the kill switch: paused = true turns every grant off at once, false turns them back on. An owner or admin only;
                          every change is a dated line in behandlingshistorik.
POST /grants/review       mark postings a rule let through as reviewed: they leave Att göra's "Bokfört enligt regel" and the agent
                          briefing's list.
"""

from typing import Annotated

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent.grants.controls import mark_company_grant_uses_reviewed, set_company_grants_paused, stage_grant_revocation
from api.agent.router import router
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZBool, ZodModel, ZString, max_len, min_len, uuid


class PauseBody(ZodModel):
  paused: ZBool


class ReviewBody(ZodModel):
  use_ids: Annotated[list[Annotated[ZString, uuid()]], min_len(1), max_len(500)]


@router.post("/grants/{id}/revoke", summary="Propose to revoke a rule for automatic booking", response_model=None)
@with_route_context("grant.revoke", require_write=True, uuid_params={"id": "GRANT_NOT_FOUND"})
async def revoke_grant(ctx: RouteContext, id: str) -> Response:
  outcome = await stage_grant_revocation(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, user_label=ctx.user.email, grant_id=id, log=ctx.log)
  if not outcome["ok"]:
    return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": {"operation_id": outcome["operationId"]}})


@router.post("/grants/pause", summary="Turn every rule for automatic booking off or on", response_model=None)
@with_route_context("grant.pause", require_admin=True)
async def pause_grants(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, PauseBody)
  except ValidationFailed as failed:
    return failed.response
  outcome = await set_company_grants_paused(ctx.session, ctx.company_id, body.paused)
  if not outcome["ok"]:
    return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": {"paused": body.paused, "changed": not outcome["unchanged"]}})


@router.post("/grants/review", summary="Mark postings booked by a rule as reviewed", response_model=None)
@with_route_context("grant.review", require_write=True)
async def review_grant_postings(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, ReviewBody)
  except ValidationFailed as failed:
    return failed.response
  outcome = await mark_company_grant_uses_reviewed(ctx.session, ctx.company_id, body.use_ids)
  if not outcome["ok"]:
    return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": {"reviewed": outcome["reviewed"]}})
