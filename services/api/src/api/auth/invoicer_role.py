"""The invoicing-only company role (src/lib/auth/invoicer-role.ts). Only what the events feed needs before auth ports the
file (auth.api.04): the role, its API scopes and roleAllowsScope, copied verbatim (stubs/events.csv; RULINGS ruling 1).
"""

INVOICER_ROLE = "invoicer"

INVOICER_API_SCOPES: tuple[str, ...] = (
  "customers:read",
  "customers:write",
  "invoices:read",
  "invoices:draft",
  "invoices:write",
  "articles:read",
  "articles:write",
)
"""The API scopes an invoicer membership may use: customers, invoices and articles."""


def is_invoicer_role(role: str | None) -> bool:
  return role == INVOICER_ROLE


def role_allows_scope(role: str | None, scope: str | None) -> bool:
  """Every role but invoicer may (the key's own scopes still apply). An invoicer may only use the INVOICER_API_SCOPES;
  a door with no scope or one that only needs any valid key ('authenticated') is refused."""
  if not is_invoicer_role(role):
    return True
  return scope is not None and scope != "authenticated" and scope in INVOICER_API_SCOPES
