"""The package start gate (port of src/lib/modules/package-gate.ts, tenancy.api.07).

Stub (PLAN 4.10): tenancy owns the port; with_route_context's package gate (platform.delta.03) needs it.
"""

from dataclasses import dataclass
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

PACKAGE_OFF_CODE = "PACKAGE_OFF"

PackageOffReason = Literal["turned_off_by_company", "off_in_profile"]


class PackageOffDetails(TypedDict):
  package_id: str
  package_name: str
  reason: PackageOffReason
  resolution: str


@dataclass(frozen=True)
class PackageOffRefusal:
  code: Literal["PACKAGE_OFF"]
  package_id: str
  # Swedish, with the package's name and where to switch it on.
  message_sv: str
  message_en: str
  # The registry status (409).
  status: int
  # What the envelopes carry as details.
  details: PackageOffDetails


def start_package_for_key(key: str) -> str | None:
  """The package a door key starts work in, or None when the door is not a start."""
  raise PortStub("src/lib/modules/package-doors.ts:startPackageForKey")


def package_off_refusal(package_id: str, reason: PackageOffReason) -> PackageOffRefusal:
  raise PortStub("src/lib/modules/package-gate.ts:packageOffRefusal")


async def package_start_refusal(session: AsyncSession, company_id: UUID, package_id: str) -> PackageOffRefusal | None:
  """The refusal for a start door of `package_id`, or None when the package is on."""
  raise PortStub("src/lib/modules/package-gate.ts:packageStartRefusal")
