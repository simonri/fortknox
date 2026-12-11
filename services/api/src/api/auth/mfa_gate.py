"""Which API paths skip the MFA (AAL2) gate (port of src/lib/auth/api-mfa-gate.ts).

The paths are Accounted's, `/api` prefix included: the gate is asked about the URL the client called, and the
Bearer-auth surfaces (`/api/v1/*`, the MCP endpoint) keep their Accounted spellings (PLAN 1 decision 4). Fortknox
mounts the internal routes without `/api`, so `api_path_skips_mfa_gate_internal` asks the same question of a path
as FastAPI sees it.

- Bearer-authenticated surfaces skip it only when an Authorization header is present: scoped by path, never by the
  header alone, which an attacker controls.
- The AAL1 escape hatch: `/api/account/*` and `/api/company*` (onboarding, MFA enrolment, a first password).
- The MCP OAuth endpoints (`/api/mcp-oauth/*`) carry their own PKCE security.
- The session routes that exist to reach AAL2 or to leave the session (AAL1_SESSION_ROUTES): signing in, MFA
  status/enrol/verify/unenrol, the user's own `/api/auth/me` (read only), and logout. Each authenticates itself (or needs no
  session at all). `/api/auth/session-token` is deliberately not here: it hands out a data-access token.
"""

# Routes whose auth contract IS the Authorization header.
BEARER_AUTH_PREFIXES = ("/api/v1/", "/api/extensions/ext/mcp-server/mcp")

# Exact paths (and, for /api/auth/mfa, its sub-routes) of the AAL1 session routes described above.
AAL1_SESSION_ROUTES = (
  "/api/auth/login",
  "/api/auth/logout",
  "/api/auth/otp",
  "/api/auth/sso",
  "/api/auth/oauth",
  "/api/auth/anonymous",
  "/api/auth/me",
  "/api/auth/mfa",
)


# Accounted's /api/auth/me is a GET-only read (requireSessionAllowingAal1). Fortknox's /v1/auth/me, spelled as it,
# also takes PATCH (users.timezone): only the read is the AAL1 session route, a write stays behind the gate.
READ_ONLY_AAL1_SESSION_ROUTES = frozenset({"/api/auth/me"})


def _is_aal1_session_route(pathname: str, method: str) -> bool:
  if pathname in READ_ONLY_AAL1_SESSION_ROUTES and method.upper() not in ("GET", "HEAD"):
    return False
  return any(pathname == route or (route == "/api/auth/mfa" and pathname.startswith(f"{route}/")) for route in AAL1_SESSION_ROUTES)


def api_path_skips_mfa_gate(pathname: str, has_authorization_header: bool, method: str = "GET") -> bool:
  if has_authorization_header and any(pathname.startswith(prefix) for prefix in BEARER_AUTH_PREFIXES):
    return True
  return pathname.startswith(("/api/account/", "/api/company", "/api/mcp-oauth/")) or _is_aal1_session_route(pathname, method)


# The first path segments of Accounted's public API (src/app/api/v1/*, the routes.csv rows with public_v1 == yes).
# Only these are Accounted's API-key surface under `/v1`. Fortknox's own `/v1` routes (/v1/auth/me, which the web
# token calls, and /v1/mcp-connector) are web-session routes and are spelled as internal paths, so the session
# timeout and the MFA gate apply to them as to every other web-session route.
ACCOUNTED_PUBLIC_V1_SEGMENTS = frozenset({"api-key", "byra", "companies", "health", "openapi.json", "operations", "portfolio", "webhook-deliveries"})


def accounted_internal_path(pathname: str) -> str:
  """A path as the FastAPI app mounts it, spelled as Accounted's: an `/api` path is already Accounted's;
  `/v1/<segment>` is `/api/v1/<segment>` for Accounted's public API (mounted at both `/api/v1` and `/v1`) and
  `/api/<rest>` for Fortknox's own `/v1` routes; every other internal route gains `/api`."""
  if pathname == "/api" or pathname.startswith("/api/"):
    return pathname
  if pathname == "/v1" or pathname.startswith("/v1/"):
    rest = pathname[len("/v1") :]
    segment = rest.lstrip("/").split("/", 1)[0]
    return f"/api{pathname}" if segment in ACCOUNTED_PUBLIC_V1_SEGMENTS else f"/api{rest}"
  return f"/api{pathname}"


def api_path_skips_mfa_gate_internal(pathname: str, has_authorization_header: bool, method: str = "GET") -> bool:
  """The same rule for a path as the FastAPI app sees it (accounted_internal_path)."""
  return api_path_skips_mfa_gate(accounted_internal_path(pathname), has_authorization_header, method)
