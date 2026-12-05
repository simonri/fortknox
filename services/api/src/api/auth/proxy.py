"""The auth session gate (port of src/lib/supabase/middleware.ts updateSession, the request half of src/proxy.ts).

Accounted ran this as Next.js middleware in front of every page and every /api request. Fortknox has no edge in front
of a server-rendered app: the web app is an SPA and the API verifies bearer tokens. The decision logic is kept here,
framework-free, as `update_session(request, user, deps)`, and two thin adapters feed it (api.auth.session_gate):

- the API dependency runs it for every internal API request (the `/api` branch: the session-timeout 401 and the MFA
  gate for web sessions), with the request path spelled as Accounted's (`/api` + path);
- `POST /auth/session-gate` runs it for a page navigation the SPA is about to make (the page branches: the login,
  MFA, set-password, onboarding, byrå and home-domain bounces, the books gate), and answers the decision as data.

What changed with the platform (DECISIONS 2026-11-16, auth.api.03):
- The caller is the verified Auth0 token's user (or none), resolved before the gate runs; there is no Supabase
  cookie session to refresh, so the stale-refresh-token cleanup and the rotated-cookie carry-over have no
  counterpart.
- The session-timeout state lives in Redis per (user, Auth0 session) (api.auth.session_timeout), not in a cookie. A
  refused (tampered or expired) session-bound state is left in place, so every later request of that session is
  refused too, which is what Accounted's local sign-out achieved; a new sign-in is a new Auth0 session and mints a
  fresh state. A state not bound to a session is cleared on refusal instead (see _release_unbound_state).
- Whether the user has a verified factor comes from the token's claim (api.auth.require_auth.has_verified_factor:
  claim first, the identity provider when the claim is missing, None when unknown), and the assurance level from the
  verified token (`UserInfo.aal`). Unknown factor state fails closed (stepped up), as require_auth does.
- Cookie writes (the auth-method hint clear, home-ok, locale, company and books-gate cookies) are returned as data;
  the SPA holds those cookies and sends them back in the gate request.

At f55bc8614 (auth.delta.03), without a counterpart: the session the auth service could not check (a rate-limited or
unreachable GoTrue: the Auth0 token is verified here, there is no per-request auth round trip or refresh), the signed
no-verified-factor and active-company verdicts the proxy forwarded to the route and the render (the API checks the
token's claim and resolves the company itself, so a forged header has nothing to reach), and the Supabase session
cookie's options and legacy upgrade.
"""

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol
from urllib.parse import parse_qsl, quote, quote_plus, urlsplit

import structlog
from starlette.datastructures import Headers

from api.auth.cookie_options import ServerCookieOptions, expired_cookie_options, http_only_cookie_options, request_protocol_from_headers
from api.auth.mfa import mfa_step_up_applies, should_enforce_mfa
from api.auth.mfa_gate import api_path_skips_mfa_gate
from api.auth.passwords import user_has_password
from api.auth.proxy_timing import (
  PROXY_TIMING_HEADER,
  ProxyTimings,
  classify_proxy_request,
  create_proxy_timings,
  format_proxy_server_timing,
  proxy_route_template,
  should_log_proxy_completion,
  timed,
)
from api.auth.request_repeat_report import describe_repeated_request, reaches_repeat_threshold
from api.auth.safe_return_to import _resolve_absolute_path, safe_return_to
from api.auth.schemas import UserInfo
from api.auth.session_timeout import (
  SESSION_AUTH_METHOD_HINT_COOKIE,
  SESSION_ENDED_REASON,
  SESSION_TIMEOUT_REASON_HEADER,
  SessionAuthMethod,
  SessionTimeoutReason,
  api_request_skips_session_timeout,
  create_session_timeout_state,
  evaluate_session_timeout,
  get_session_timeout_config,
  is_session_auth_method,
  session_state_matches_user,
  session_state_needs_remint,
  sign_session_timeout_state,
  verify_session_timeout_state,
)
from api.common.observability.timing_headers import should_expose_timing_headers
from api.companies.no_company_routes import is_formation_path, is_no_company_dashboard_path
from api.workspace.legal import LEGAL_PATHS

log = structlog.get_logger("proxy")

# Marker that the signed-in user is on their home domain, so the affinity check costs zero queries on the hot path.
# The value is scoped to BOTH the user and the host (`userId~host`).
HOME_DOMAIN_OK_COOKIE = "gnubok-home-ok"
HOME_DOMAIN_OK_MAX_AGE = 15 * 60
COMPANY_COOKIE = "gnubok-company-id"
LOCALE_COOKIE = "gnubok-locale"
DEFAULT_LOCALE = "sv"
SUPPORTED_LOCALES = ("sv", "en")
DEFAULT_PLATFORM_URL = "https://app.gnubok.se"

MFA_REQUIRED_BODY = {"error": "MFA-verifiering krävs."}


def is_locale(value: object) -> bool:
  return isinstance(value, str) and value in SUPPORTED_LOCALES


def home_domain_ok_value(user_id: str, host: str) -> str:
  return f"{user_id}~{host}"


# Public API endpoints that never read the session: the build-version probe every open tab polls, the health probe and
# the anonymous client log sink. Exact paths only; every route that does read the session keeps the full treatment.
SESSIONLESS_API_PATHS = frozenset({"/api/version", "/api/health", "/api/log"})


# ── Request, response, user ───────────────────────────────────────────────────────────────────────────────────


def _normalise_path(path: str) -> str:
  """The pathname a WHATWG URL parser gives `origin + path` (dot segments resolved)."""
  if not path.startswith("/"):
    path = "/" + path
  if path.startswith(("//", "/\\")):
    return path
  return _resolve_absolute_path(path) or "/"


@dataclass(frozen=True, slots=True)
class ProxyRequest:
  """The request as the gate reads it: the full URL (origin, path and query), the headers, the cookies and the method."""

  url: str
  headers: Mapping[str, str] = field(default_factory=dict)
  cookies: Mapping[str, str] = field(default_factory=dict)
  method: str = "GET"

  @property
  def origin(self) -> str:
    parts = urlsplit(self.url)
    return f"{parts.scheme}://{parts.netloc}"

  @property
  def hostname(self) -> str:
    return (urlsplit(self.url).hostname or "").lower()

  @property
  def pathname(self) -> str:
    return _normalise_path(urlsplit(self.url).path or "/").split("?", 1)[0]

  @property
  def search(self) -> str:
    query = urlsplit(self.url).query
    return f"?{query}" if query else ""

  def param(self, name: str) -> str | None:
    """URLSearchParams.get: the first value, form-decoded."""
    for key, value in parse_qsl(urlsplit(self.url).query, keep_blank_values=True):
      if key == name:
        return value
    return None

  def header(self, name: str) -> str | None:
    lowered = name.lower()
    for key, value in self.headers.items():
      if key.lower() == lowered:
        return value
    return None


@dataclass(frozen=True, slots=True)
class CookieWrite:
  """A Set-Cookie the gate asks for. `max_age=0` with an empty value clears the cookie."""

  name: str
  value: str
  path: str = "/"
  max_age: int | None = None
  http_only: bool = False
  secure: bool = False
  same_site: Literal["lax", "strict", "none"] | None = None


@dataclass(slots=True)
class ProxyResponse:
  """The gate's verdict: `status` 200 passes the request on (NextResponse.next), 307 redirects to `location`, 401 and
  403 answer `body` as JSON."""

  status: int = 200
  location: str | None = None
  body: dict[str, Any] | None = None
  headers: dict[str, str] = field(default_factory=dict)
  cookies: list[CookieWrite] = field(default_factory=list)

  @property
  def passed(self) -> bool:
    return self.status == 200

  def cookie(self, name: str) -> CookieWrite | None:
    """The last write of `name` (cookies.get on the response)."""
    for write in reversed(self.cookies):
      if write.name == name:
        return write
    return None

  def set_cookie(self, write: CookieWrite) -> None:
    self.cookies = [c for c in self.cookies if c.name != write.name]
    self.cookies.append(write)


@dataclass(frozen=True, slots=True)
class GateUser:
  """The signed-in caller: our users.id, the address, and the verified token."""

  id: str
  email: str | None
  info: UserInfo


@dataclass(frozen=True, slots=True)
class ResolvedCompany:
  company_id: str | None
  locale: str | None
  degraded: bool


@dataclass(frozen=True, slots=True)
class HostBrand:
  id: str
  team_id: str


@dataclass(frozen=True, slots=True)
class BooksGate:
  action: Literal["pass", "redirect"]
  to: str | None = None


class ProxyDeps(Protocol):
  """What the gate looks up. The database implementation is api.auth.session_gate.DatabaseProxyDeps."""

  platform_url: str

  def normalize_host(self, host: str) -> str: ...
  async def has_verified_factor(self, user: GateUser) -> bool | None: ...
  async def get_session_state(self, user_id: str, session_id: str | None) -> str | None: ...
  async def set_session_state(self, user_id: str, session_id: str | None, value: str) -> None: ...
  async def clear_session_state(self, user_id: str, session_id: str | None) -> None: ...
  async def auto_logout_preference(self, user_id: str) -> bool | None: ...
  async def has_set_password(self, user_id: str) -> bool | None: ...
  async def resolve_company(self, user_id: str) -> ResolvedCompany: ...
  async def is_byra_member(self, user_id: str) -> bool: ...
  async def has_bankid_enrichment(self, user_id: str) -> bool: ...
  async def byra_brand_domains(self, user_id: str) -> list[str] | None: ...
  async def has_canonical_homed_company(self, user_id: str) -> bool | None: ...
  async def resolve_brand_by_host(self, host: str) -> HostBrand | None: ...
  async def has_company_under_team(self, user_id: str, team_id: str) -> bool | None: ...
  async def is_email_on_brand_allowlist(self, brand_id: str, email: str) -> bool: ...
  def decide_books_gate(self, *, pathname: str, search: str, cookie_company_id: str | None, active_company_id: str) -> BooksGate: ...


# ── URL helpers (WHATWG URL / URLSearchParams serialisation) ─────────────────────────────────────────────────


def _encode_uri_component(value: str) -> str:
  return quote(value, safe="-_.!~*'()")


def _form_encode(value: str) -> str:
  """application/x-www-form-urlencoded, as URLSearchParams serialises: alphanumerics and *-._ stay, space is '+'."""
  return quote_plus(value, safe="*").replace("~", "%7E")


def _absolute(path_and_query: str, origin: str) -> str:
  """`new URL(path, origin).toString()` for a path that starts with a single '/'."""
  return f"{origin}{path_and_query}"


def _origin_of(url: str) -> str:
  parts = urlsplit(url)
  return f"{parts.scheme}://{(parts.hostname or '').lower()}{f':{parts.port}' if parts.port else ''}"


# ── Entry point ───────────────────────────────────────────────────────────────────────────────────────────────


async def update_session(
  request: ProxyRequest,
  user: GateUser | None,
  deps: ProxyDeps,
  *,
  timing: ProxyTimings | None = None,
  started_ms: int | None = None,
) -> ProxyResponse:
  """Run the gate and emit one structured log line with per-phase timings; outside production the same numbers
  travel as a response header (`Server-Timing` on pages, `X-Proxy-Timing` on /api, whose Server-Timing the route
  wrapper owns). Token-carrying paths are collapsed before logging."""
  start = started_ms if started_ms is not None else int(time.time() * 1000)
  timing = timing or create_proxy_timings()
  response = await _update_session_inner(request, user, deps, timing)
  total_ms = int(time.time() * 1000) - start
  pathname = request.pathname
  kind = classify_proxy_request(pathname, request.headers)
  if should_expose_timing_headers():
    response.headers[PROXY_TIMING_HEADER if kind == "api" else "Server-Timing"] = format_proxy_server_timing(timing, total_ms)
  if should_log_proxy_completion(kind, brought_session(request)):
    log.info(
      "proxy completed",
      kind=kind,
      route=proxy_route_template(pathname),
      status=response.status,
      **timing.as_dict(),
      totalMs=total_ms,
    )
  return response


def brought_session(request: ProxyRequest) -> bool:
  """Whether the request brought a web session, read from what it sent, before (and whatever) the token resolved to.
  Accounted read its session cookie (`sb-<ref>-auth-token`); Fortknox's web session is the Auth0 bearer of the web app,
  so it is an Authorization header outside the machine surfaces whose bearer is their own credential (/api/v1, the MCP
  endpoint, the probes and the OAuth routes: api_request_skips_session_timeout). The page adapter forwards the
  header of the gate request (api.auth.session_gate)."""
  return request.header("authorization") is not None and not api_request_skips_session_timeout(request.pathname, True)


def _request_protocol(request: ProxyRequest) -> str:
  """x-forwarded-proto's first hop, else the request URL's own scheme (`request.nextUrl.protocol`)."""
  return request_protocol_from_headers(Headers(headers=dict(request.headers))) or f"{urlsplit(request.url).scheme}:"


def _cookie(name: str, value: str, options: ServerCookieOptions) -> CookieWrite:
  return CookieWrite(
    name,
    value,
    path=options["path"],
    max_age=options.get("max_age"),
    http_only=options["http_only"],
    secure=options["secure"],
    same_site=options["same_site"],
  )


async def _update_session_inner(request: ProxyRequest, user: GateUser | None, deps: ProxyDeps, timing: ProxyTimings) -> ProxyResponse:
  response = ProxyResponse()
  pathname = request.pathname

  # The public probes and the log sink never read the session: no lookups and no cookie writes.
  if pathname in SESSIONLESS_API_PATHS:
    return response

  # Every cookie the gate writes is HttpOnly (and Secure over TLS), the locale cookie excepted (DECISIONS 2026-12-05).
  request_protocol = _request_protocol(request)

  # One line when a session keeps repeating a request, with what the logs otherwise cannot tell.
  if user is not None:
    route = proxy_route_template(pathname)
    if reaches_repeat_threshold(f"{user.id} {request.method} {route}"):
      log.warning(
        "one session keeps repeating a request",
        operation="request_repeated",
        userId=user.id,
        route=route,
        **describe_repeated_request(method=request.method, url=request.url, headers=request.headers),
      )

  timeout_config = get_session_timeout_config()
  has_authorization_header = request.header("authorization") is not None

  if user is None:
    _clear_auth_method_hint(request, response)
  elif timeout_config.enabled and not api_request_skips_session_timeout(pathname, has_authorization_header):
    session_id = user.info.session_id
    encoded_state = await timed(timing, "sessionMs", lambda: deps.get_session_state(user.id, session_id))
    verified_state = verify_session_timeout_state(encoded_state)

    if encoded_state and not verified_state:
      await _release_unbound_state(deps, user, None)
      return _session_timeout_response(request, response, "absolute", "password")

    state_matches = verified_state is not None and session_state_matches_user(verified_state, user.id, session_id)

    if verified_state is None or not state_matches or session_state_needs_remint(verified_state):
      hinted = request.cookies.get(SESSION_AUTH_METHOD_HINT_COOKIE)
      method: SessionAuthMethod = hinted if is_session_auth_method(hinted) else "password"  # type: ignore[assignment]
      auto_logout = await timed(timing, "sessionMs", lambda: deps.auto_logout_preference(user.id))

      # Unknown preference (failed read): mint nothing, so no fail-open snapshot gets persisted; the next request
      # retries the read.
      if auto_logout is not None:
        # A matching pre-toggle state keeps its timers: upgrading the shape must not restart the absolute window.
        state = (
          {**verified_state, "autoLogout": auto_logout}
          if verified_state is not None and state_matches
          else create_session_timeout_state(user_id=user.id, session_id=session_id, method=method, auto_logout=auto_logout)
        )
        signed = sign_session_timeout_state(state)
        if signed:
          await deps.set_session_state(user.id, session_id, signed)
          _clear_auth_method_hint(request, response)
    else:
      reason = evaluate_session_timeout(verified_state, timeout_config)
      if reason:
        await _release_unbound_state(deps, user, verified_state)
        return _session_timeout_response(request, response, reason, verified_state["method"])

  # ── API routes ──────────────────────────────────────────────────────────────────────────────────────────────
  # Routes authenticate themselves; the gate closes the MFA gap for web sessions. Bearer-auth surfaces (/api/v1,
  # the MCP endpoint) and the AAL1 escape hatches / OAuth routes pass straight through (api_path_skips_mfa_gate).
  if pathname.startswith("/api"):
    skip_mfa_gate = api_path_skips_mfa_gate(pathname, has_authorization_header, request.method)
    if not skip_mfa_gate and user is not None and mfa_step_up_applies(user.info):
      has_factor = await timed(timing, "mfaMs", lambda: deps.has_verified_factor(user))
      if has_factor is not False and _verified_aal(user) != "aal2":
        response.status = 403
        response.body = dict(MFA_REQUIRED_BODY)
        return response
    return response

  # Invite pages: accessible to everyone, signed in or not.
  if pathname.startswith("/invite"):
    return response

  # Public payslip pages: the token in the URL is the authentication.
  if pathname.startswith("/payslip"):
    return response

  # The token links opened without an account, each resolved server-side against its own table: the signatory link
  # (/koppla, bank_connect_invites), the payment signing link (/betala, payment_signing_links), the attest mail's link
  # (/attest/, supplier_invoice_attest_links), the signing link (/signera/, signing_request_signers) and the reminder
  # mail's answer link (/invoice-action/, invoice_reminders).
  if pathname.startswith(("/koppla", "/betala", "/attest/", "/signera/", "/invoice-action/")):
    return response

  # The public check of a signed copy: the browser hashes the file, only the SHA-256 is sent.
  if pathname == "/verifiera":
    return response

  # Reset-password is reachable in both auth states.
  if pathname.startswith("/reset-password"):
    return response

  # Email-change confirmations are reachable in both auth states. A hook-built link waits on /auth/confirm for its
  # click (apps/web lib/auth/confirm-link.ts), so that page passes with the same markers (middleware.ts at f55bc8614,
  # brought over early by auth.delta.01).
  if pathname.startswith("/auth/email-change") or (
    pathname.startswith(("/auth/callback", "/auth/confirm")) and (request.param("type") == "email_change" or request.param("flow") == "email_change")
  ):
    return response

  # Public agent-discovery and API docs surfaces.
  if pathname in ("/llms.txt", "/llms-full.txt", "/docs") or pathname.startswith("/docs/"):
    return response

  # The legal documents (terms, privacy policy, DPA, sub-processor list) are read before an account exists.
  if pathname in LEGAL_PATHS:
    return response

  # Public auth routes: a signed-in user goes where the auth page would have sent them, the dashboard otherwise.
  if pathname.startswith(("/login", "/register", "/auth", "/sandbox")):
    if user is not None:
      carries_destination = pathname.startswith(("/login", "/register"))
      destination = safe_return_to(request.param("next"), "/") if carries_destination else "/"
      return _redirect(response, _absolute(destination, request.origin))
    return response

  # Protected routes: require authentication. A request that brought a session and has no user had it ended (signed
  # out elsewhere, removed, its token refused), and /login says so.
  if user is None:
    return _bounce_to_auth(request, response, "/login", SESSION_ENDED_REASON if brought_session(request) else None)

  # ── Home-domain affinity (WL) ───────────────────────────────────────────────────────────────────────────────
  redirect_to, cache_ok = await _resolve_home_domain_outcome(deps, user, request)
  if redirect_to:
    return _redirect(response, redirect_to)
  if cache_ok:
    response.set_cookie(
      _cookie(
        HOME_DOMAIN_OK_COOKIE,
        home_domain_ok_value(user.id, deps.normalize_host(request.hostname)),
        http_only_cookie_options(HOME_DOMAIN_OK_MAX_AGE, request_protocol),
      )
    )

  # /mfa/enroll: gate behind has-password (a BankID-only user must set a password first). Accounted read the flag
  # from a fresh getUser(); the token's app_metadata is the login-time copy, so a password set since then (POST
  # /account/password writes users.has_password) is read from the users row.
  if pathname.startswith("/mfa/enroll"):
    if not await _has_password(deps, user):
      inner_return_to = request.param("returnTo")
      mfa_target = f"/mfa/enroll{f'?returnTo={_encode_uri_component(inner_return_to)}' if inner_return_to else ''}"
      return _redirect(response, _absolute(f"/account/set-password?returnTo={_encode_uri_component(mfa_target)}", request.origin))
    return response

  # Other MFA pages: accessible to authenticated users (AAL1+).
  if pathname.startswith("/mfa/"):
    return response

  # The escape hatch from the BankID/MFA lockout.
  if pathname.startswith("/account/set-password"):
    return response

  resolved: list[ResolvedCompany] = []

  async def resolve_company_once() -> ResolvedCompany:
    if not resolved:
      resolved.append(await timed(timing, "companyMs", lambda: deps.resolve_company(user.id)))
    return resolved[0]

  # MFA enforcement: a user with a verified factor is stepped up to AAL2 whatever FORTKNOX_REQUIRE_MFA says, and a
  # user without one is sent to enrol only while the flag requires MFA.
  has_factor = await timed(timing, "mfaMs", lambda: deps.has_verified_factor(user))
  step_up_owed = has_factor is not False and mfa_step_up_applies(user.info)
  enrolment_owed = has_factor is False and should_enforce_mfa(user.info)
  if (step_up_owed or enrolment_owed) and _verified_aal(user) != "aal2":
    if step_up_owed:
      return _bounce_to_auth(request, response, "/mfa/verify")
    # MFA required but no factor enrolled yet: force enrolment, except for users with no companies.
    if (await resolve_company_once()).company_id:
      return _bounce_to_auth(request, response, "/mfa/enroll")

  # Forward the pathname so layouts can branch on it.
  response.headers["x-pathname"] = pathname

  cookie_company_id = request.cookies.get(COMPANY_COOKIE)
  company = await resolve_company_once()
  company_id, db_locale, degraded = company.company_id, company.locale, company.degraded

  # A company cookie we can no longer resolve is cleared; never on degraded resolution.
  if not degraded and cookie_company_id and cookie_company_id != company_id:
    response.set_cookie(_cookie(COMPANY_COOKIE, "", expired_cookie_options(request_protocol)))

  # Sync the locale cookie from user_preferences. Accounted made it HttpOnly (only its server read it); the web app
  # reads it from document.cookie, so it keeps script access and takes the helper's other attributes (DECISIONS
  # 2026-12-05, auth.delta.02).
  cookie_locale = request.cookies.get(LOCALE_COOKIE)
  effective_locale = db_locale if is_locale(db_locale) else DEFAULT_LOCALE
  if not degraded and cookie_locale != effective_locale:
    locale_options = http_only_cookie_options(60 * 60 * 24 * 365, request_protocol)
    response.set_cookie(replace(_cookie(LOCALE_COOKIE, effective_locale, locale_options), http_only=False))

  # Routes that stay accessible when the user has no active company, the dashboard pages (Profil and the
  # delete-account page) and the formation page from the list shared with the dashboard layout.
  is_no_company_allowed = (
    pathname.startswith(("/onboarding", "/select-company", "/api/account/", "/api/company"))
    or is_formation_path(pathname)
    or is_no_company_dashboard_path(pathname)
  )

  if not company_id:
    if is_no_company_allowed:
      return response
    # Degraded resolution: the user's companies are unknown, not absent. Fail open.
    if degraded:
      return response

    # Byrå team members (any role) with zero client companies home to the empty cockpit.
    if await deps.is_byra_member(user.id):
      if pathname.startswith(("/byra", "/clients", "/companies/new", "/settings", "/api/")):
        return response
      return _redirect(response, _absolute("/byra", request.origin))

    destination = "/select-company" if await deps.has_bankid_enrichment(user.id) else "/onboarding"
    return _redirect(response, _absolute(destination, request.origin))

  response.set_cookie(_cookie(COMPANY_COOKIE, company_id, http_only_cookie_options(60 * 60 * 24 * 365, request_protocol)))

  if pathname.startswith(("/select-company", "/companies/new", "/onboarding")):
    return response

  # First-session books gate (issue #2438).
  books_gate = deps.decide_books_gate(
    pathname=pathname,
    search=request.search,
    cookie_company_id=request.cookies.get(_books_gate_cookie()),
    active_company_id=company_id,
  )
  if books_gate.action == "redirect" and books_gate.to:
    return _redirect(response, _absolute(books_gate.to, request.origin))

  return response


def _books_gate_cookie() -> str:
  from api.onboarding.service import BOOKS_GATE_COOKIE

  return BOOKS_GATE_COOKIE


async def _release_unbound_state(deps: ProxyDeps, user: GateUser, state: Mapping[str, Any] | None) -> None:
  """A refused state stays in place for a session-bound slot (every later request of that Auth0 session is refused
  too, Accounted's local sign-out). A slot that is not bound to a session (a token without a session id, a dev token,
  or a state minted without one) would match every later session of the user, so it is cleared on refusal, as
  Accounted cleared the cookie: the client logs out on the refusal and the next sign-in mints a fresh state."""
  if user.info.session_id is None or (state is not None and state.get("sessionId") is None):
    await deps.clear_session_state(user.id, user.info.session_id)


async def _has_password(deps: ProxyDeps, user: GateUser) -> bool:
  """user_has_password with the fresh users.has_password on top: the column is only ever set true by POST
  /account/password (signup leaves it false whatever the account's password state), so true means a password was set
  and anything else (false, no row, a failed read) defers to the token's flags (has_password, else inferred from
  bankid_linked)."""
  if await deps.has_set_password(user.id) is True:
    return True
  return user_has_password(user.info)


def _verified_aal(user: GateUser) -> str | None:
  """The assurance level of the verified token; None (no claim) fails both MFA gates closed, and is logged."""
  aal = user.info.aal
  if not isinstance(aal, str):
    log.error("[middleware] verified token carries no aal; treating session as not MFA-assured")
    return None
  return aal


def _clear_auth_method_hint(request: ProxyRequest, response: ProxyResponse) -> None:
  if SESSION_AUTH_METHOD_HINT_COOKIE not in request.cookies:
    return
  response.set_cookie(_cookie(SESSION_AUTH_METHOD_HINT_COOKIE, "", expired_cookie_options()))


def _redirect(response: ProxyResponse, location: str) -> ProxyResponse:
  """A 307 that keeps the cookie writes already queued on `response`."""
  response.status = 307
  response.location = location
  response.body = None
  return response


def _session_timeout_response(request: ProxyRequest, response: ProxyResponse, reason: SessionTimeoutReason, method: SessionAuthMethod) -> ProxyResponse:
  _clear_auth_method_hint(request, response)
  response.headers["Cache-Control"] = "no-store"

  if request.pathname.startswith("/api"):
    response.status = 401
    response.body = {
      "error": {
        "code": "SESSION_EXPIRED",
        "message": "Sessionen har upphört på grund av inaktivitet." if reason == "idle" else "Sessionen har upphört av säkerhetsskäl.",
        "message_en": "The session expired due to inactivity." if reason == "idle" else "The session expired for security reasons.",
        "reason": reason,
      }
    }
    response.headers[SESSION_TIMEOUT_REASON_HEADER] = reason
    return response

  params = [("reason", reason), ("method", method)]
  destination = safe_return_to(request.pathname + request.search, "/")
  if destination != "/":
    params.append(("next", destination))
  query = "&".join(f"{_form_encode(k)}={_form_encode(v)}" for k, v in params)
  return _redirect(response, _absolute(f"/login?{query}", request.origin))


# Which query parameter each auth page reads its post-auth destination from.
AUTH_DESTINATION_PARAM = {"/login": "next", "/mfa/verify": "returnTo", "/mfa/enroll": "returnTo"}


def _bounce_to_auth(
  request: ProxyRequest,
  response: ProxyResponse,
  target: Literal["/login", "/mfa/verify", "/mfa/enroll"],
  reason: Literal["ended"] | None = None,
) -> ProxyResponse:
  """Bounce to an auth page, remembering where the user was heading (same-origin relative paths only, through
  safe_return_to); the original query string never travels onto the auth page. `reason` (SESSION_ENDED_REASON) tells
  /login the browser had a session that is gone: a fixed word, never anything from the request."""
  destination = safe_return_to(request.pathname + request.search, "/")
  location = _absolute(target, request.origin)
  query: list[str] = []
  if destination != "/":
    query.append(f"{AUTH_DESTINATION_PARAM[target]}={_encode_uri_component(destination)}")
  if reason:
    query.append(f"reason={reason}")
  if query:
    location += "?" + "&".join(query)
  return _redirect(response, location)


# ── Home-domain affinity ──────────────────────────────────────────────────────────────────────────────────────


def is_affinity_exempt_host(host: str) -> bool:
  """Hosts that carry no brand affinity: local dev and direct deployment URLs."""
  return not host or host == "localhost" or host.endswith((".localhost", ".vercel.app")) or re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host, re.ASCII) is not None


async def _resolve_home_domain_outcome(deps: ProxyDeps, user: GateUser, request: ProxyRequest) -> tuple[str | None, bool]:
  """(redirect URL or None, cache_ok). Rules (product call 2026-08-05):
  1. A byrå team member's home is their brand's domain: any other product host redirects there, EXCEPT on the
     canonical platform host when the member also has a company homed there.
  2. A non-member on a brand domain redirects to the platform app URL, UNLESS one of their companies is homed under
     that brand's team, or their email is on the brand's signup allowlist.
  3. Everyone else stays put.
  Lookup failures fail open with no caching."""
  stay: tuple[str | None, bool] = (None, False)
  host = deps.normalize_host(request.hostname)
  if is_affinity_exempt_host(host):
    return stay
  if request.cookies.get(HOME_DOMAIN_OK_COOKIE) == home_domain_ok_value(user.id, host):
    return stay

  byra_domains = await deps.byra_brand_domains(user.id)
  if byra_domains is None:
    log.error("[middleware] home-domain byrå lookup failed")
    return stay
  byra_domains = [deps.normalize_host(d) for d in byra_domains if d]
  path_and_query = request.pathname + request.search
  if byra_domains:
    if host in byra_domains:
      return None, True
    canonical_host = deps.normalize_host(urlsplit(deps.platform_url or DEFAULT_PLATFORM_URL).hostname or "")
    if host == canonical_host:
      homed = await deps.has_canonical_homed_company(user.id)
      if homed is None:
        log.error("[middleware] home-domain canonical-company lookup failed")
        return stay
      if homed:
        return None, True
    return _absolute(path_and_query, f"https://{byra_domains[0]}"), False

  host_brand = await deps.resolve_brand_by_host(host)
  if host_brand is None:
    return None, True

  is_client = await deps.has_company_under_team(user.id, host_brand.team_id)
  if is_client is None:
    log.error("[middleware] home-domain client lookup failed")
    return stay
  if is_client:
    return None, True

  if user.email and await deps.is_email_on_brand_allowlist(host_brand.id, user.email):
    return None, True

  platform_origin = _origin_of(deps.platform_url or DEFAULT_PLATFORM_URL)
  if deps.normalize_host(urlsplit(platform_origin).hostname or "") == host:
    return None, True
  return _absolute(path_and_query, platform_origin), False
