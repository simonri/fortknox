"""Stub of src/lib/permissions/shadow.ts (tenancy) until tenancy ports it."""

from collections.abc import Callable
from typing import Any

from api.common.port_stub import PortStub


def session_shadow(*, door: str, method: str, pathname: str, company_id: str, user_id: str, role: str | None) -> Callable[[dict[str, Any]], None]:
  """The permission-shadow recorder for one cookie-session request: call it once with what the request's checks did."""
  raise PortStub("src/lib/permissions/shadow.ts:sessionShadow")
