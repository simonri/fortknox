"""The session confined to one company and one signed-in user (port of src/lib/auth/company-scoped-client.ts,
auth.api.04).

Stub (PLAN 4.10): auth owns the port; the invoicer's scoped routes in with_route_context (platform.delta.03) need it.
"""

from typing import Any, TypedDict

from api.common.port_stub import PortStub


class CompanyScope(TypedDict):
  company_id: str
  # The signed-in user the requests are made for: user tables are filtered to them.
  user_id: str


def create_company_scoped_session(scope: CompanyScope, log: Any = None) -> Any:
  """The session for one company and one signed-in user (createCompanyScopedClient)."""
  raise PortStub("src/lib/auth/company-scoped-client.ts:createCompanyScopedClient")
