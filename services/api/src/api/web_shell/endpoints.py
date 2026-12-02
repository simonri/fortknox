"""Web shell routes:

  GET /dashboard/context      what the dashboard layout renders (Accounted's src/app/(dashboard)/layout.tsx reads)
  GET /dashboard/worklist-badges  the nav badge counts (Accounted's src/lib/hooks/use-worklist-badges.ts reads)
  GET /manifest.webmanifest   the host-aware PWA manifest (Accounted's src/app/manifest.ts, which Next served there)

Public, as Accounted's proxy matcher left manifest.webmanifest alone: it is listed in the session gate's page routes
(api.auth.session_gate.PAGE_ROUTE_PATHS). The edge routes the web app's /manifest.webmanifest here.
"""

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.http import private_no_store
from api.companies.http import RouteUser, require_auth
from api.companies.trusted_origin import request_host
from api.postgres import DBSession
from api.web_shell.dashboard import DashboardRequest, build_dashboard_context
from api.web_shell.service import build_manifest
from api.web_shell.worklist import get_worklist_badges

router = APIRouter(tags=["web_shell"])

MANIFEST_PATH = "/manifest.webmanifest"


@router.get("/dashboard/context", summary="What the dashboard shell renders for the signed-in user", response_model=None)
async def dashboard_context(
  request: Request,
  route_session: DBSession,
  route_user: RouteUser,
  pending_invite: Annotated[bool, Query(description="The SPA holds the pre-auth invite cookie (gnubok-invite-token)")] = False,
  host: Annotated[str | None, Query(description="The host the SPA is served on (window.location.host)")] = None,
) -> Response:
  """The server half of Accounted's (dashboard)/layout.tsx: the active company, the switcher list, the byrå team, the
  brand-domain bounce, the entitlements and the nav flags, in one read. The host is the one the SPA is served on: the
  SPA names it (it calls the API cross-origin), else x-forwarded-host, then host, as the layout read them. Brand
  hosts drive navigation (bounce, signpost, switcher partition), never access: membership is the boundary."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return private_no_store(user)
  if host is None:
    host = request.headers.get("x-forwarded-host")
  if host is None:
    host = request.headers.get("host") or ""
  body = await build_dashboard_context(
    route_session,
    user,
    DashboardRequest(host=host, has_pending_invite_cookie=pending_invite, app_metadata=route_user.app_metadata if route_user is not None else None),
  )
  return private_no_store(JSONResponse(jsonable_encoder(body)))


@router.get("/dashboard/worklist-badges", summary="The nav badge counts for one company", response_model=None)
async def worklist_badges(
  route_session: DBSession,
  route_user: RouteUser,
  company_id: Annotated[UUID, Query(description="The company whose worklist the nav shows (the active company)")],
) -> Response:
  """Accounted's useWorklistBadges reads (src/lib/hooks/use-worklist-badges.ts): unbooked bank and skattekonto rows,
  and agent operations awaiting review. A company the caller is not a member of counts 0, as RLS answered it."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return private_no_store(user)
  body = await get_worklist_badges(route_session, user.id, company_id)
  return private_no_store(JSONResponse(body))


@router.get(MANIFEST_PATH, summary="The web app manifest for the requested host", response_model=None)
async def manifest(request: Request, session: DBSession) -> Response:
  body = await build_manifest(request_host(request), session=session)
  # Next answered a manifest route with JSON.stringify's output as application/manifest+json.
  return Response(json.dumps(body, ensure_ascii=False, separators=(",", ":")), media_type="application/manifest+json")
