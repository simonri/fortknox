"""The package start gate (port of src/lib/modules/package-gate.ts, tenancy.api.07).

Stub (PLAN 4.10): tenancy owns the port; with_route_context's package gate (platform.delta.03) needs it.
"""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

PACKAGE_OFF_CODE = "PACKAGE_OFF"

PackageOffReason = Literal["turned_off_by_company", "off_in_profile"]


def package_off_refusal(package_id: str, reason: PackageOffReason) -> Any:
  """The PACKAGE_OFF refusal (409) for `package_id`, with its Swedish and English messages and details."""
  raise PortStub("src/lib/modules/package-gate.ts:packageOffRefusal")


async def package_start_refusal(session: AsyncSession, company_id: UUID, package_id: str) -> Any:
  """The refusal for a start door of `package_id`, or None when the package is on."""
  raise PortStub("src/lib/modules/package-gate.ts:packageStartRefusal")
