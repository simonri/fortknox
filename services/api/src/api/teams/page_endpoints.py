"""The server halves of the byrå cockpit pages (tenancy.web.01): what Accounted's server components read before
rendering, as routes the TanStack pages call.

  GET /byra/overview       src/app/(dashboard)/byra/page.tsx and clients/page.tsx: fetchClientOverview
  GET /byra/kpi            src/app/(dashboard)/byra/kpi/page.tsx: fetchByraKpiOverview for the URL's period preset
                           and company chips
  GET /clients/new-client  src/app/companies/new-client/page.tsx: the byrå owner/admin gate and the team the new
                           client company binds to

Team-scoped like the rest of the cockpit: the user is authenticated (requireAuth), no active company is needed. A
caller the page redirected answers `redirect` (the page's target) instead of the data.
"""

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.companies.http import RouteUser, require_auth
from api.parties import service as parties
from api.postgres import DBSession
from api.teams import byra, kpi
from api.teams.endpoints import router


@router.get("/byra/overview", summary="The byrå cockpit's client overview, for its pages", response_model=None)
async def byra_overview(route_session: DBSession, route_user: RouteUser) -> Response:
  """fetchClientOverview as the cockpit pages (Hem, Klienter) read it: the signed-in user only, no active company
  (GET /clients is the withRouteContext route, which needs one)."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  overview = await byra.fetch_client_overview(route_session, user.id)
  if overview is None:
    # Not a byrå team member: the cockpit is byrå-exclusive in v1.
    return JSONResponse({"data": {"redirect": "/"}})
  return JSONResponse(jsonable_encoder({"data": {"redirect": None, "team": overview.team, "role": overview.role, "clients": overview.clients}}))


@router.get("/byra/kpi", summary="The byrå cockpit's Nyckeltal overview", response_model=None)
async def byra_kpi(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  # typeof params.period === 'string' ? ... : undefined; a repeated param was an array there, ignored.
  periods = request.query_params.getlist("period")
  period = periods[0] if len(periods) == 1 else None
  companies = request.query_params.getlist("companies")
  companies_param = companies[0] if len(companies) == 1 else None
  company_ids = [i for i in companies_param.split(",") if len(i) > 0] if companies_param else None

  overview = await kpi.fetch_byra_kpi_overview(route_session, user.id, preset=period, company_ids=company_ids)
  if overview is None:
    # Not a byrå team member: the page redirected to the dashboard.
    return JSONResponse({"data": {"redirect": "/"}})
  return JSONResponse(jsonable_encoder({"data": {"redirect": None, **overview}}))


@router.get("/clients/new-client", summary="Who may create a byrå client company, and on which team", response_model=None)
async def new_client_context(route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  membership = await byra.get_byra_membership(route_session, user.id)
  if membership is None:
    return JSONResponse({"data": {"redirect": "/"}})
  # Creation is a commercial act (+1 on the byrå's invoice): owner/admin only, as create_company_with_owner enforces.
  if membership.role not in ("owner", "admin"):
    return JSONResponse({"data": {"redirect": "/clients"}})
  return JSONResponse(
    {"data": {"redirect": None, "userId": str(user.id), "teamId": membership.team_id, "companySearchEnabled": parties.is_scb_configured()}}
  )
