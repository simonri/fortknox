"""The switchable packages (src/lib/modules/packages.ts, tenancy.api.07).

Stub (PLAN 4.10) for platform.tests.09 (tests/pg/package-winding-down): tenancy.api.07 ports PACKAGES. Until then the
list is read through `packages()`, which raises.
"""

from typing import Any

from api.common.port_stub import PortStub


def packages() -> list[dict[str, Any]]:
  """packages.ts PACKAGES: every package definition ({id, switchable, ...}), in the registry's order."""
  raise PortStub("src/lib/modules/packages.ts:PACKAGES")
