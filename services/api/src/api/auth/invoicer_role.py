"""The invoicing-only company role (port of src/lib/auth/invoicer-role.ts, auth.api.04).

Stub (PLAN 4.10): auth owns the port; with_route_context's invoicer gate (platform.delta.03) needs it.
"""

from typing import Literal

from api.common.port_stub import PortStub

InvoicerRouteAccess = Literal["scoped", "session"]


def invoicer_route_access(method: str, pathname: str) -> InvoicerRouteAccess | None:
  """How an invoicer may reach this request, or None when the route is outside the allowlist."""
  raise PortStub("src/lib/auth/invoicer-role.ts:invoicerRouteAccess")
