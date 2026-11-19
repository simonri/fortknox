"""Receipt hunt (Kvittojakten) routes: port of src/app/api/receipt-hunt/agent-handoff/route.ts (purchasing.api.01).

GET /receipt-hunt/agent-handoff   whether the Kvittojakten button shows outside Hem: the user's connected AI clients
                                  and the Att göra row's own count of posted verifikat without underlag
"""

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent import service as agent_service
from api.common.route_context import RouteContext, with_route_context
from api.expenses.router import router
from api.onboarding import service as onboarding_service


@router.get("/receipt-hunt/agent-handoff", summary="Receipt hunt agent handoff", response_model=None)
@with_route_context("receipt_hunt.agent_handoff")
async def receipt_hunt_agent_handoff(request: Request, ctx: RouteContext) -> Response:
  """`clients` is which of Claude / ChatGPT / Grok this user has connected over MCP; `count` is the Att göra row's own
  number, so the button and the row never disagree. Read-only. The TS read api_keys with the service client (keys
  follow the person, not the company); here the request's session reads them by user, as tenancy scopes only
  company-scoped models."""
  clients = await onboarding_service.load_connected_ai_clients(ctx.session, ctx.user.id)
  count = await agent_service.count_verifikat_missing_document(ctx.session, ctx.company_id)
  return JSONResponse({"data": {"clients": clients, "count": count}})
