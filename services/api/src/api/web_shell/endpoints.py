"""Web shell routes:

  GET /manifest.webmanifest   the host-aware PWA manifest (Accounted's src/app/manifest.ts, which Next served there)

Public, as Accounted's proxy matcher left manifest.webmanifest alone: it is listed in the session gate's page routes
(api.auth.session_gate.PAGE_ROUTE_PATHS). The edge routes the web app's /manifest.webmanifest here.
"""

import json

from fastapi import APIRouter, Request
from starlette.responses import Response

from api.companies.trusted_origin import request_host
from api.postgres import DBSession
from api.web_shell.service import build_manifest

router = APIRouter(tags=["web_shell"])

MANIFEST_PATH = "/manifest.webmanifest"


@router.get(MANIFEST_PATH, summary="The web app manifest for the requested host", response_model=None)
async def manifest(request: Request, session: DBSession) -> Response:
  body = await build_manifest(request_host(request), session=session)
  # Next answered a manifest route with JSON.stringify's output as application/manifest+json.
  return Response(json.dumps(body, ensure_ascii=False, separators=(",", ":")), media_type="application/manifest+json")
