"""Stubs of Accounted's src/lib/modules/capabilities.ts, stored-profile.ts and obligations.ts (tenancy.api.06/.07),
read by the dashboard layout for the menu's gates (needed by web_shell.delta.01). PLAN 4.10.

The dashboard context composes them as the layout did and answers the empty surface (nothing hidden) until tenancy
ports them."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def read_stored_profile(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  """stored-profile.ts readStoredProfile: the company's capability profile ({id, version}), None when it has none."""
  raise PortStub("src/lib/modules/stored-profile.ts:readStoredProfile")


def capability_inputs_from_entitlements(company: dict[str, Any], entitlements: dict[str, Any]) -> dict[str, Any]:
  """capabilities.ts capabilityInputsFromEntitlements."""
  raise PortStub("src/lib/modules/capabilities.ts:capabilityInputsFromEntitlements")


def resolve_capabilities(inputs: dict[str, Any]) -> dict[str, Any]:
  """capabilities.ts resolveCapabilities."""
  raise PortStub("src/lib/modules/capabilities.ts:resolveCapabilities")


def switched_off_package_ids(capabilities: dict[str, Any]) -> list[str]:
  """capabilities.ts switchedOffPackageIds."""
  raise PortStub("src/lib/modules/capabilities.ts:switchedOffPackageIds")


def capability_surface(capabilities: dict[str, Any]) -> dict[str, list[str]]:
  """capabilities.ts capabilitySurface: {hidden, notForLegalForm} module ids."""
  raise PortStub("src/lib/modules/capabilities.ts:capabilitySurface")


def capability_surface_without_company(entity_type: Any) -> dict[str, list[str]]:
  """capabilities.ts capabilitySurfaceWithoutCompany."""
  raise PortStub("src/lib/modules/capabilities.ts:capabilitySurfaceWithoutCompany")


async def load_open_obligations(session: AsyncSession, company_id: UUID, package_ids: list[str]) -> dict[str, list[str]]:
  """obligations.ts loadOpenObligations: the open obligations of the switched-off packages."""
  raise PortStub("src/lib/modules/obligations.ts:loadOpenObligations")


async def load_company_capabilities(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  """capabilities.ts loadCompanyCapabilities: the company's resolved capabilities (packages with availability,
  reasons and open_obligations), None when the company is not found. Stub (PLAN 4.10), needed by platform.tests.09
  (tests/pg/package-winding-down)."""
  raise PortStub("src/lib/modules/capabilities.ts:loadCompanyCapabilities")
