"""The pending-work counts of the active company (port of src/app/api/worklist/counts/route.ts).

GET /worklist/counts   {data: {counts per worklist category, total, overdueInvoices}}: the Att göra surfaces and their refetch after
                       an inline action. The per-person rows (documents_to_sign) are counted for the caller.
"""

from starlette.responses import JSONResponse, Response

from api.agent import hem_inputs
from api.agent.router import router
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context


@router.get("/worklist/counts", summary="The company's pending-work counts", response_model=None)
@with_route_context("worklist.counts")
async def worklist_counts(ctx: RouteContext) -> Response:
  counts = await hem_inputs.get_worklist_counts(ctx.session, ctx.company_id, user_id=ctx.user.id)
  return JSONResponse({"data": to_js_value(counts)})
