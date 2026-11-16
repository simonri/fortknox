"""The two adapters of the auth session gate (api.auth.proxy, the port of src/lib/supabase/middleware.ts), and the
database lookups it runs on.

- `api_session_gate`: a dependency on every internal API route (api.api), the gate's `/api` branch. The path is
  spelled as Accounted's (`/api` + path; the MCP endpoint as Accounted's MCP path) so the skip lists match. A refusal
  (the session-timeout 401, the MFA 403 `MFA-verifiering krävs.`) is raised as SessionGateRefusal and answered by
  `session_gate_refusal_handler`.
- `POST /auth/session-gate`: the page branches, for the navigation the SPA is about to make. The SPA sends the URL
  it is opening and the gate cookies it holds, and gets the verdict back as data (status 200 to render, 307 with a
  location to go to instead, the cookie writes to apply).
"""

from typing import Any
from urllib.parse import urlsplit

import structlog
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.brand_signup_gate import is_email_on_brand_allowlist
from api.auth.proxy import BooksGate, GateUser, HostBrand, ProxyRequest, ProxyResponse, ResolvedCompany, update_session
from api.auth.proxy_timing import create_proxy_timings, now_ms
from api.auth.require_auth import OptionalUserInfo, has_verified_factor
from api.auth.schemas import UserInfo
from api.auth.session_timeout import api_request_skips_session_timeout, fetch_auto_logout_preference, get_session_timeout_config, session_timeout_store
from api.common.port_stub import PortStub
from api.postgres import DBSession
from api.settings import settings
from api.users.service import user_service

log = structlog.get_logger("proxy")

SESSION_GATE_PATH = "/auth/session-gate"
ACCOUNTED_MCP_PATH = "/api/extensions/ext/mcp-server/mcp"

# Fortknox API routes that port Accounted routes outside /api (routes.csv): the proxy treated those as pages (the PKCE
# callback as an auth page, the docs and llms.txt as public, .well-known outside its matcher), never as /api, so the
# /api branch does not apply to them. The session-gate endpoint is the page gate itself.
PAGE_ROUTE_PATHS = ("/auth/callback", SESSION_GATE_PATH, "/llms.txt", "/llms-full.txt")
PAGE_ROUTE_PREFIXES = ("/docs/", "/.well-known/")


# ── Lookups ───────────────────────────────────────────────────────────────────────────────────────────────────


class DatabaseProxyDeps:
  """The gate's lookups against Postgres, Redis and the owner modules (tenancy's brand and active-company
  resolution, onboarding's books gate)."""

  def __init__(self, session: AsyncSession) -> None:
    self.session = session
    self.platform_url = settings.FRONTEND_BASE_URL

  def normalize_host(self, host: str) -> str:
    from api.companies.service import normalize_host

    return normalize_host(host)

  async def has_verified_factor(self, user: GateUser) -> bool | None:
    return await has_verified_factor(user.info)

  async def get_session_state(self, user_id: str, session_id: str | None) -> str | None:
    return await session_timeout_store.get(user_id, session_id)

  async def set_session_state(self, user_id: str, session_id: str | None, value: str) -> None:
    await session_timeout_store.set(user_id, session_id, value)

  async def clear_session_state(self, user_id: str, session_id: str | None) -> None:
    await session_timeout_store.clear(user_id, session_id)

  async def auto_logout_preference(self, user_id: str) -> bool | None:
    return await fetch_auto_logout_preference(self.session, user_id)

  async def _rows(self, sql: str, params: dict[str, Any]) -> list[Any] | None:
    """The rows, or None when the query failed (inside a savepoint, so the request's transaction survives)."""
    try:
      async with self.session.begin_nested():
        return list((await self.session.execute(text(sql), params)).all())
    except Exception as e:
      log.exception("[middleware] lookup failed", error=repr(e))
      return None

  async def resolve_company(self, user_id: str) -> ResolvedCompany:
    """resolveCompanyForMiddleware: the gated RPC while the multi-user seat gate is armed, the ungated one otherwise; a
    failed call or no row degrades (fail open), never reads as "no companies"; a fallback answer is written back to
    user_preferences (non-fatal, logged)."""
    from api.companies import service as companies

    try:
      row: Any = (
        await companies.resolve_active_company_gated(self.session, companies.MULTI_USER_GRACE_DAYS)
        if companies.is_multi_user_enforced()
        else await companies.resolve_active_company(self.session)
      )
    except PortStub:
      raise
    except Exception as e:
      log.exception("[middleware] resolve_active_company rpc failed", error=repr(e))
      return ResolvedCompany(None, None, degraded=True)

    if row is None:
      log.error("[middleware] resolve_active_company returned no row for authenticated user")
      return ResolvedCompany(None, None, degraded=True)

    company_id = str(row.company_id) if row.company_id else None
    if company_id and row.used_fallback:
      try:
        async with self.session.begin_nested():
          await self.session.execute(
            text(
              """INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
              ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id"""
            ),
            {"u": user_id, "c": company_id},
          )
      except Exception as e:
        log.exception("[middleware] active company write-back failed", error=repr(e))

    return ResolvedCompany(company_id, row.locale, degraded=False)

  async def is_byra_member(self, user_id: str) -> bool:
    rows = await self._rows(
      "SELECT tm.role FROM team_members tm JOIN teams t ON t.id = tm.team_id WHERE tm.user_id = :u AND t.kind = 'byra'",
      {"u": user_id},
    )
    return bool(rows)

  async def has_bankid_enrichment(self, user_id: str) -> bool:
    return bool(await self._rows("SELECT user_id FROM bankid_enrichment WHERE user_id = :u", {"u": user_id}))

  async def byra_brand_domains(self, user_id: str) -> list[str] | None:
    rows = await self._rows(
      """SELECT b.domain FROM team_members tm JOIN teams t ON t.id = tm.team_id AND t.kind = 'byra'
      JOIN brands b ON b.team_id = t.id WHERE tm.user_id = :u ORDER BY tm.created_at, tm.id""",
      {"u": user_id},
    )
    return None if rows is None else [r.domain for r in rows if r.domain]

  async def has_canonical_homed_company(self, user_id: str) -> bool | None:
    """A membership in a company with no team, or whose team has no brand."""
    rows = await self._rows(
      """SELECT 1 FROM company_members cm JOIN companies c ON c.id = cm.company_id
      WHERE cm.user_id = :u AND (c.team_id IS NULL OR NOT EXISTS (SELECT 1 FROM brands b WHERE b.team_id = c.team_id)) LIMIT 1""",
      {"u": user_id},
    )
    return None if rows is None else bool(rows)

  async def resolve_brand_by_host(self, host: str) -> HostBrand | None:
    from api.companies.service import resolve_brand_by_host

    brand = await resolve_brand_by_host(host)
    return HostBrand(id=brand.id, team_id=brand.team_id) if brand else None

  async def has_company_under_team(self, user_id: str, team_id: str) -> bool | None:
    rows = await self._rows(
      "SELECT cm.company_id FROM company_members cm JOIN companies c ON c.id = cm.company_id WHERE cm.user_id = :u AND c.team_id = :t LIMIT 1",
      {"u": user_id, "t": team_id},
    )
    return None if rows is None else bool(rows)

  async def is_email_on_brand_allowlist(self, brand_id: str, email: str) -> bool:
    return await is_email_on_brand_allowlist(self.session, brand_id, email)

  def decide_books_gate(self, *, pathname: str, search: str, cookie_company_id: str | None, active_company_id: str) -> BooksGate:
    from api.onboarding.service import decide_books_gate

    decision = decide_books_gate(pathname=pathname, search=search, cookie_company_id=cookie_company_id, active_company_id=active_company_id)
    return BooksGate(decision.action, decision.to)


async def gate_user(session: AsyncSession, info: UserInfo | None) -> GateUser | None:
  """The verified caller as the gate sees it; None without a token, and for an erased account (Accounted's getUser
  failed for one, so the gate saw no user)."""
  if info is None:
    return None
  if await user_service.is_anonymized_sub(session, info.sub):
    return None
  user = await user_service.get_or_create_by_sub(session, info.sub, info.email)
  return GateUser(id=str(user.id), email=info.email or user.email, info=info)


# ── The API adapter ───────────────────────────────────────────────────────────────────────────────────────────


class SessionGateRefusal(Exception):
  def __init__(self, verdict: ProxyResponse) -> None:
    super().__init__(verdict.status)
    self.verdict = verdict


async def session_gate_refusal_handler(_request: Request, exc: Exception) -> Response:
  assert isinstance(exc, SessionGateRefusal)
  verdict = exc.verdict
  return JSONResponse(verdict.body, status_code=verdict.status, headers=verdict.headers)


def accounted_api_path(path: str) -> str:
  """The path as Accounted spelled it: internal routes gain `/api`, `/v1` is `/api/v1`, the MCP endpoint is
  Accounted's MCP path."""
  mcp_path = urlsplit(settings.MCP_RESOURCE_URL).path or "/mcp"
  if path == mcp_path or path.startswith(f"{mcp_path}/"):
    return ACCOUNTED_MCP_PATH + path[len(mcp_path) :]
  if path == "/api" or path.startswith("/api/"):
    return path
  return f"/api{path}"


async def api_session_gate(request: Request, response: Response, session: DBSession, info: OptionalUserInfo) -> None:
  """The gate's `/api` branch for one internal API request: nothing to do without a signed-in caller."""
  path = request.url.path
  if path in PAGE_ROUTE_PATHS or path == "/docs" or path.startswith(PAGE_ROUTE_PREFIXES) or info is None:
    return
  started = now_ms()
  timing = create_proxy_timings()
  query = f"?{request.url.query}" if request.url.query else ""
  proxy_request = ProxyRequest(
    url=f"{request.url.scheme}://{request.url.netloc}{accounted_api_path(path)}{query}",
    headers=dict(request.headers),
    cookies=dict(request.cookies),
  )
  # The database is only needed when the session-timeout state is read (it is keyed by our user id); a path where
  # only the MFA gate applies is decided from the verified token alone, as Accounted's proxy did without a query.
  config = get_session_timeout_config()
  if config.enabled and not api_request_skips_session_timeout(proxy_request.pathname, proxy_request.header("authorization") is not None):
    user = await gate_user(session, info)
    if user is None:
      return
  else:
    user = GateUser(id=info.sub, email=info.email, info=info)
  verdict = await update_session(proxy_request, user, DatabaseProxyDeps(session), timing=timing, started_ms=started)
  if not verdict.passed:
    raise SessionGateRefusal(verdict)
  for name, value in verdict.headers.items():
    response.headers[name] = value


# ── The page adapter ──────────────────────────────────────────────────────────────────────────────────────────


class SessionGateBody(BaseModel):
  url: str = Field(description="The absolute URL the web app is about to open (origin, path and query).")
  cookies: dict[str, str] = Field(default_factory=dict, description="The gate cookies the web app holds.")


async def post_session_gate(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  try:
    body = SessionGateBody.model_validate_json(await request.body())
  except ValueError:
    return JSONResponse({"error": "Invalid request"}, status_code=400)
  parts = urlsplit(body.url)
  if parts.scheme not in ("http", "https") or not parts.netloc:
    return JSONResponse({"error": "Invalid request"}, status_code=400)

  started = now_ms()
  user = await gate_user(session, info)
  verdict = await update_session(ProxyRequest(url=body.url, cookies=body.cookies), user, DatabaseProxyDeps(session), started_ms=started)
  return JSONResponse(
    {
      "data": {
        "status": verdict.status,
        "location": verdict.location,
        "body": verdict.body,
        "headers": verdict.headers,
        "cookies": [
          {
            "name": c.name,
            "value": c.value,
            "path": c.path,
            "maxAge": c.max_age,
            "httpOnly": c.http_only,
            "secure": c.secure,
            "sameSite": c.same_site,
          }
          for c in verdict.cookies
        ],
      }
    },
    headers={"Cache-Control": "no-store"},
  )
