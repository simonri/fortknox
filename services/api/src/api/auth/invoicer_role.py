"""The invoicing-only company role (src/lib/auth/invoicer-role.ts). Only what the events feed and with_route_context's
invoicer gate need before auth ports the file (auth.api.04): the role, its API scopes and roleAllowsScope, copied
verbatim (stubs/events.csv; RULINGS ruling 1), and invoicerRouteAccess as a stub (PLAN 4.10, platform.delta.03).
"""

from typing import Literal

from api.common.port_stub import PortStub

InvoicerRouteAccess = Literal["scoped", "session"]

# The invoicing-only company role (company_members.role).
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
  """Whether `role` is the invoicing-only role. The TS body (a comparison), so with_route_context's gate is never
  skipped for an invoicer before auth.api.04 lands: invoicer_route_access then raises, and the route fails closed."""
  return role == INVOICER_ROLE


def role_allows_scope(role: str | None, scope: str | None) -> bool:
  """Every role but invoicer may (the key's own scopes still apply). An invoicer may only use the INVOICER_API_SCOPES;
  a door with no scope or one that only needs any valid key ('authenticated') is refused."""
  if not is_invoicer_role(role):
    return True
  return scope is not None and scope != "authenticated" and scope in INVOICER_API_SCOPES


def invoicer_route_access(method: str, pathname: str) -> InvoicerRouteAccess | None:
  """How an invoicer may reach this request, or None when the route is outside the allowlist."""
  raise PortStub("src/lib/auth/invoicer-role.ts:invoicerRouteAccess")
