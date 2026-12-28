"""The registers as the doors answer them (src/lib/bolaget/view.ts, corporate.api.05).

Stubs for the routes of corporate.api.01, which land before the library."""

from typing import Any

from api.common.port_stub import PortStub


def roles_view(roles: Any) -> Any:
  """rolesView: The roles, signatory rules and who signs. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/view.ts:rolesView")


def share_events_view(data: Any) -> list[dict[str, Any]]:
  """shareEventsView: The entries with party and class names. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/view.ts:shareEventsView")


def share_register_view(data: Any, roles: Any) -> dict[str, Any]:
  """shareRegisterView: The register on its day with holders, classes and share capital check. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/view.ts:shareRegisterView")
