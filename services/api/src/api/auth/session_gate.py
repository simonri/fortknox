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
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.auth.brand_signup_gate import is_email_on_brand_allowlist
from api.auth.mfa import mfa_step_up_applies
from api.auth.mfa_gate import accounted_internal_path, api_path_skips_mfa_gate
from api.auth.proxy import SESSIONLESS_API_PATHS, BooksGate, CookieWrite, GateUser, HostBrand, ProxyRequest, ProxyResponse, ResolvedCompany, update_session
from api.auth.proxy_timing import create_proxy_timings, now_ms, timed
from api.auth.require_auth import OptionalUserInfo, UnmarkedUserInfo, has_verified_factor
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
PAGE_ROUTE_PATHS = ("/auth/callback", SESSION_GATE_PATH, "/llms.txt", "/llms-full.txt", "/manifest.webmanifest")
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

  async def has_set_password(self, user_id: str) -> bool | None:
    """users.has_password, which POST /account/password sets true when the user sets a password (the token's
    app_metadata copy is the one minted at login); None when the read failed or there is no row."""
    rows = await self._rows("SELECT has_password FROM users WHERE id = CAST(:u AS uuid)", {"u": user_id})
    return None if not rows else bool(rows[0].has_password)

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
  user = await user_service.get_or_create_by_sub(session, info.sub, info.email, email_verified=info.email_verified)
  return GateUser(id=str(user.id), email=info.email or user.email, info=info)


async def _is_erased(session: AsyncSession, sub: str) -> bool | None:
  """Whether the token's account was erased; None when the lookup failed (inside a savepoint, so the request's
  transaction survives). A failed lookup keeps the token's user, so the MFA gate still fails closed, and the route,
  which reads the database itself, answers for the database."""
  try:
    async with session.begin_nested():
      return await user_service.is_anonymized_sub(session, sub)
  except Exception as e:
    log.exception("[middleware] erased-account lookup failed", error=repr(e))
    return None


# ── The API adapter ───────────────────────────────────────────────────────────────────────────────────────────


class SessionGateRefusal(Exception):
  def __init__(self, verdict: ProxyResponse) -> None:
    super().__init__(verdict.status)
    self.verdict = verdict


# The scope key where SessionGateCookieMiddleware collects the passing gate's cookie writes, and the one for its
# response headers (X-Proxy-Timing outside production).
GATE_COOKIES_SCOPE_KEY = "fortknox.session_gate_cookies"
GATE_HEADERS_SCOPE_KEY = "fortknox.session_gate_headers"


def set_verdict_cookies(response: Response, cookies: list[CookieWrite]) -> None:
  """The gate's cookie writes as Set-Cookie headers on `response` (Accounted's copyResponseCookies on its 401/403)."""
  for c in cookies:
    response.set_cookie(c.name, c.value, max_age=c.max_age, path=c.path, secure=c.secure, httponly=c.http_only, samesite=c.same_site)


class SessionGateCookieMiddleware:
  """Carries a passing gate's cookie writes and response headers onto whatever response the request ends with
  (Accounted's supabaseResponse: NextResponse.next() with the cookies and X-Proxy-Timing set, which Next merged into
  the route's response). FastAPI drops a dependency's Response when the route returns its own Response object or
  raises, so the writes travel in the ASGI scope instead and are applied here at `http.response.start`, the route's
  own error answers included. A header the route set itself is kept."""

  def __init__(self, app: ASGIApp) -> None:
    self.app = app

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
      await self.app(scope, receive, send)
      return
    cookies: list[CookieWrite] = []
    gate_headers: dict[str, str] = {}
    scope[GATE_COOKIES_SCOPE_KEY] = cookies
    scope[GATE_HEADERS_SCOPE_KEY] = gate_headers

    async def send_with_cookies(message: Message) -> None:
      if message["type"] == "http.response.start" and (cookies or gate_headers):
        headers = MutableHeaders(scope=message)
        for name, value in gate_headers.items():
          if name not in headers:
            headers[name] = value
        if cookies:
          carrier = Response()
          set_verdict_cookies(carrier, cookies)
          for value in carrier.headers.getlist("set-cookie"):
            headers.append("set-cookie", value)
      await send(message)

    await self.app(scope, receive, send_with_cookies)


def _carry_verdict(request: Request, response: Response, verdict: ProxyResponse) -> None:
  carried_cookies: list[CookieWrite] | None = request.scope.get(GATE_COOKIES_SCOPE_KEY)
  carried_headers: dict[str, str] | None = request.scope.get(GATE_HEADERS_SCOPE_KEY)
  if carried_cookies is None or carried_headers is None:
    # Not behind SessionGateCookieMiddleware (an app without it): FastAPI's own responses still get them.
    for name, value in verdict.headers.items():
      response.headers[name] = value
    set_verdict_cookies(response, verdict.cookies)
  else:
    carried_headers.update(verdict.headers)
    carried_cookies.extend(verdict.cookies)


async def session_gate_refusal_handler(_request: Request, exc: Exception) -> Response:
  assert isinstance(exc, SessionGateRefusal)
  verdict = exc.verdict
  response = JSONResponse(verdict.body, status_code=verdict.status, headers=verdict.headers)
  set_verdict_cookies(response, verdict.cookies)
  return response


def accounted_api_path(path: str) -> str:
  """The path as Accounted spelled it: the MCP endpoint is Accounted's MCP path, everything else as
  api.auth.mfa_gate.accounted_internal_path spells it (internal routes gain `/api`; `/v1` is `/api/v1` only for
  Accounted's public API, Fortknox's own `/v1` routes are internal paths)."""
  mcp_path = urlsplit(settings.MCP_RESOURCE_URL).path or "/mcp"
  if path == mcp_path or path.startswith(f"{mcp_path}/"):
    return ACCOUNTED_MCP_PATH + path[len(mcp_path) :]
  return accounted_internal_path(path)


def is_page_route_path(path: str) -> bool:
  """A Fortknox API route that ports an Accounted route outside /api (the proxy saw it as a page, not as /api)."""
  return path in PAGE_ROUTE_PATHS or path == "/docs" or path.startswith(PAGE_ROUTE_PREFIXES)


async def api_session_gate(request: Request, response: Response, session: DBSession, info: UnmarkedUserInfo) -> None:
  """The gate's `/api` branch for one internal API request (an anonymous caller passes; the gate may still clear a
  leftover auth-method hint cookie)."""
  path = request.url.path
  if is_page_route_path(path):
    return
  # Accounted's authMs timed getUser(); here the token was verified by the request_user dependency before this
  # runs, so authMs times the account lookups that stand in for getUser (the erased check, the user row).
  started = now_ms()
  timing = create_proxy_timings()
  query = f"?{request.url.query}" if request.url.query else ""
  proxy_request = ProxyRequest(
    url=f"{request.url.scheme}://{request.url.netloc}{accounted_api_path(path)}{query}",
    headers=dict(request.headers),
    cookies=dict(request.cookies),
    method=request.method,
  )
  # The user row is only needed when the session-timeout state is read (it is keyed by our user id); a path where
  # only the MFA gate applies is decided from the verified token, once the account is known not to be erased (an
  # erased account's getUser failed in Accounted, so the proxy saw no user and the route answered 401). The erased
  # check is only asked when the MFA branch could refuse; otherwise the /api branch passes whoever the caller is.
  config = get_session_timeout_config()
  has_authorization = proxy_request.header("authorization") is not None
  user: GateUser | None
  if proxy_request.pathname in SESSIONLESS_API_PATHS:
    # The public probes and the log sink never read the session: no account lookups, and update_session returns
    # before any cookie write; its outer timing header and completion log still apply, as Accounted's did.
    user = None
  elif info is None:
    # No signed-in caller: the /api branch passes (the route's own auth answers); it only clears a leftover
    # auth-method hint cookie.
    user = None
  elif config.enabled and not api_request_skips_session_timeout(proxy_request.pathname, has_authorization):
    user = await timed(timing, "authMs", lambda: gate_user(session, info))
  else:
    mfa_gate_could_refuse = (
      not api_path_skips_mfa_gate(proxy_request.pathname, has_authorization, proxy_request.method) and mfa_step_up_applies(info) and info.aal != "aal2"
    )
    erased = mfa_gate_could_refuse and await timed(timing, "authMs", lambda: _is_erased(session, info.sub))
    user = None if erased else GateUser(id=info.sub, email=info.email, info=info)
  # No user (an erased account) passes the /api branch; the route's own auth answers 401.
  verdict = await update_session(proxy_request, user, DatabaseProxyDeps(session), timing=timing, started_ms=started)
  if not verdict.passed:
    raise SessionGateRefusal(verdict)
  _carry_verdict(request, response, verdict)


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
  timing = create_proxy_timings()
  user = await timed(timing, "authMs", lambda: gate_user(session, info))
  # The gate request's own bearer is the session the page navigation brings (api.auth.proxy.brought_session): one the
  # token check refused, or an erased account's, is a session that has ended.
  authorization = request.headers.get("authorization")
  headers = {"authorization": authorization} if authorization is not None else {}
  proxy_request = ProxyRequest(url=body.url, headers=headers, cookies=body.cookies)
  verdict = await update_session(proxy_request, user, DatabaseProxyDeps(session), timing=timing, started_ms=started)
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
