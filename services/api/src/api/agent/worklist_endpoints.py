"""The pending-work counts of the active company (ports of src/app/api/worklist/{counts,badges}/route.ts).

GET /worklist/counts   {data: {counts per worklist category, total, overdueInvoices}}: the Att göra surfaces and their refetch after
                       an inline action. The per-person rows (documents_to_sign) are counted for the caller.
GET /worklist/badges   {data: {pending_operations, inbox}}: the sidebar's counts. Only the rows where waiting work is the page's whole point
                       carry one, Agentförslag and Inkorg, by the same predicates as the Att göra rows, so the menu and the home page never
                       disagree. The web app polls it while the tab is visible, so it stays these two reads, never the whole of the counts.
"""

from starlette.responses import JSONResponse, Response

from api.agent import hem_inputs
from api.agent.router import router
from api.agent.worklist.categories import count_inbox_documents, count_pending_operations
from api.agent.worklist.inbox_companions import inbox_companion_ids
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context


@router.get("/worklist/counts", summary="The company's pending-work counts", response_model=None)
@with_route_context("worklist.counts")
async def worklist_counts(ctx: RouteContext) -> Response:
  counts = await hem_inputs.get_worklist_counts(ctx.session, ctx.company_id, user_id=ctx.user.id)
  return JSONResponse({"data": to_js_value(counts)})


@router.get("/worklist/badges", summary="The sidebar's counts of waiting work", response_model=None)
@with_route_context("worklist.badges")
async def worklist_badges(ctx: RouteContext) -> Response:
  proposals = await count_pending_operations(ctx.session, ctx.company_id)
  inbox = await count_inbox_documents(ctx.session, ctx.company_id, companion_ids=inbox_companion_ids(ctx.session, ctx.company_id))
  return JSONResponse({"data": {"pending_operations": proposals, "inbox": inbox}})
