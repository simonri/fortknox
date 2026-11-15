"""Which API paths skip the MFA (AAL2) gate (port of src/lib/auth/api-mfa-gate.ts).

The paths are Accounted's, `/api` prefix included: the gate is asked about the URL the client called, and the
Bearer-auth surfaces (`/api/v1/*`, the MCP endpoint) keep their Accounted spellings (PLAN 1 decision 4). Fortknox
mounts the internal routes without `/api`, so `api_path_skips_mfa_gate_internal` asks the same question of a path
as FastAPI sees it.

- Bearer-authenticated surfaces skip it only when an Authorization header is present: scoped by path, never by the
  header alone, which an attacker controls.
- The AAL1 escape hatch: `/api/account/*` and `/api/company*` (onboarding, MFA enrolment, a first password).
- The MCP OAuth endpoints (`/api/mcp-oauth/*`) carry their own PKCE security.
"""

# Routes whose auth contract IS the Authorization header.
BEARER_AUTH_PREFIXES = ("/api/v1/", "/api/extensions/ext/mcp-server/mcp")


def api_path_skips_mfa_gate(pathname: str, has_authorization_header: bool) -> bool:
  if has_authorization_header and any(pathname.startswith(prefix) for prefix in BEARER_AUTH_PREFIXES):
    return True
  return pathname.startswith(("/api/account/", "/api/company", "/api/mcp-oauth/"))


def api_path_skips_mfa_gate_internal(pathname: str, has_authorization_header: bool) -> bool:
  """The same rule for a path as the FastAPI app sees it: internal routes are mounted without `/api`, `/api/v1`
  is mounted at both `/api/v1` and `/v1`."""
  if pathname.startswith("/api/"):
    return api_path_skips_mfa_gate(pathname, has_authorization_header)
  return api_path_skips_mfa_gate(f"/api{pathname}", has_authorization_header)
