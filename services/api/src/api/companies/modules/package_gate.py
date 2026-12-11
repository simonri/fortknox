"""The package start gate: what every door asks before it starts new work in a package (port of
src/lib/modules/package-gate.ts; api.companies.modules.package_doors names the start doors). A package that is switched
off, by the company or by its profile, refuses its start doors with PACKAGE_OFF whether it is winding down or gone;
everything else in it keeps working. A package that is on, which is every package of every company without a profile
or a switch, passes at the cost of two small reads, and only on a start door.

Light on purpose: the route context and the extension dispatcher ask it for every route, so it reads the switch itself
(the package's config row and the stored profile) with the resolver's own rule (package_switched_off), and never loads
the capabilities resolver or the obligation probes.
"""

from dataclasses import dataclass
from typing import Any, Final, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.companies.modules.packages import get_package, package_config_key
from api.companies.modules.stored_profile import read_stored_profile
from api.companies.profiles import SwitchablePackageId, package_switched_off, resolve_stored_profile

log = create_logger("modules/package-gate")

PACKAGE_OFF_CODE: Final = "PACKAGE_OFF"

type PackageOffReason = Literal["turned_off_by_company", "off_in_profile"]


class PackageOffDetails(TypedDict):
  """What the envelopes carry as details."""

  package_id: SwitchablePackageId
  package_name: str
  reason: PackageOffReason
  resolution: str


@dataclass(frozen=True, slots=True)
class PackageOffRefusal:
  code: Literal["PACKAGE_OFF"]
  package_id: SwitchablePackageId
  # Swedish, with the package's name and where to switch it on.
  message_sv: str
  message_en: str
  # The registry status (409).
  status: int
  details: PackageOffDetails


def package_off_message_sv(name_sv: str) -> str:
  """The Swedish sentence: 'Paketet Lön är avstängt ... Slå på Lön under Anpassa.'"""
  return (
    f"Paketet {name_sv} är avstängt för företaget, så inget nytt kan startas där. Det som redan är öppet fungerar som vanligt. Slå på {name_sv} under Anpassa."
  )


def package_off_message_en(name: str, name_sv: str) -> str:
  return f"The {name} package ({name_sv}) is switched off for this company, so no new work can start in it; everything already open in it keeps working. Switch {name_sv} on in Anpassa (Inställningar), or stage gnubok_enable_package for an owner or admin to approve."  # noqa: E501


def package_off_refusal(package_id: SwitchablePackageId, reason: PackageOffReason) -> PackageOffRefusal:
  pkg = get_package(package_id)
  assert pkg is not None
  return PackageOffRefusal(
    code=PACKAGE_OFF_CODE,
    package_id=package_id,
    message_sv=package_off_message_sv(pkg.name_sv),
    message_en=package_off_message_en(pkg.name, pkg.name_sv),
    status=409,
    details={
      "package_id": package_id,
      "package_name": pkg.name_sv,
      "reason": reason,
      "resolution": f"Slå på {pkg.name_sv} under Anpassa.",
    },
  )


async def package_start_refusal(session: AsyncSession, company_id: UUID | str, package_id: SwitchablePackageId) -> PackageOffRefusal | None:
  """The refusal for a start door of `package_id`, or None when the package is on. A failed read lets the request
  through: a start that should have been refused is a smaller harm than refusing work on a guess, and the company's own
  switch is read again on the next request. The savepoint keeps a failed read from aborting the caller's
  transaction."""
  pkg = get_package(package_id)
  assert pkg is not None
  try:
    async with session.begin_nested():
      choice = (
        await session.execute(
          text("SELECT enabled FROM company_capability_config WHERE company_id = CAST(:c AS uuid) AND capability_key = :k"),
          {"c": str(company_id), "k": package_config_key(package_id)},
        )
      ).scalar_one_or_none()
    stored = await read_stored_profile(session, company_id)
  except Exception as e:
    log.warn("package switch read failed: start allowed", {"companyId": str(company_id), "packageId": package_id, "error": str(e)})
    return None
  reason = package_switched_off(pkg, resolve_stored_profile(stored).definition, choice)
  return package_off_refusal(package_id, reason) if reason else None


def package_off_tool_error(refusal: PackageOffRefusal) -> dict[str, Any]:
  """The MCP error body for a refusal, the shape toToolError builds for any other failure: code, both messages,
  retryable false, and the remediation that names the package."""
  return {
    "error": {
      "code": refusal.code,
      "message_sv": refusal.message_sv,
      "message_en": refusal.message_en,
      "retryable": False,
      "remediation": {
        "description": refusal.message_en,
        "tool": "gnubok_enable_package",
        "args": {"package_id": refusal.package_id},
      },
      "details": dict(refusal.details),
    }
  }
