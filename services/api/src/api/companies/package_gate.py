"""Stubs of src/lib/modules/package-doors.ts and package-gate.ts (tenancy) until tenancy ports them."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


def start_package_for_key(key: str) -> str | None:
  """The package a door key starts work in, or None when the door is not a start."""
  raise PortStub("src/lib/modules/package-doors.ts:startPackageForKey")


async def package_start_refusal(session: AsyncSession, company_id: UUID, package_id: str) -> Any:
  """The refusal for a start door of `package_id`, or None when the package is on."""
  raise PortStub("src/lib/modules/package-gate.ts:packageStartRefusal")
