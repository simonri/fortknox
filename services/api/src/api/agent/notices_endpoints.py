"""POST /notices/dismiss: hide one notice for the calling user in the active company (port of
src/app/api/notices/dismiss/route.ts).

Dismissals are per user (a colleague still sees the notice) and per notice id. An id embeds a state discriminator, so a
dismissed notice stays hidden only until the underlying condition changes: a new failure mints a new id and surfaces again.
Dismissing a personal notice is a preference, not a company-data mutation, so a viewer may too.
"""

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent import repository
from api.agent.router import router
from api.common.api_schemas.tail import NoticeDismissSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body


@router.post("/notices/dismiss", summary="Hide a notice", response_model=None)
@with_route_context("notices.dismiss")
async def dismiss_notice(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, NoticeDismissSchema, log=ctx.log, operation="notices.dismiss")
  except ValidationFailed as failed:
    return failed.response
  await repository.dismiss_notice(ctx.session, ctx.company_id, ctx.user.id, body.notice_id)
  return JSONResponse({"data": {"dismissed": True}})
