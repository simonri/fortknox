"""The capability surface the dashboard layout reads for the menu's gates (api.web_shell.dashboard), over tenancy's
ports of src/lib/modules/{capabilities,stored-profile,obligations}.ts in api.companies.modules.

The layout composes these as Accounted's did: the inputs from the company row and the entitlements
(capabilityInputsFromEntitlements), resolved, resolved again with the open obligations of any package switched off, then
the surface. It passes plain mappings (the TS's object literals and spreads); this module turns them into the resolver's
types and back.
"""

from collections.abc import Mapping, Sequence
from dataclasses import fields, replace
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.modules import capabilities as resolver
from api.companies.modules import obligations, stored_profile

_INPUT_FIELDS = tuple(f.name for f in fields(resolver.CapabilityInputs))


async def read_stored_profile(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  """stored-profile.ts readStoredProfile: the company's capability profile ({id, version}), None when it has none."""
  profile = await stored_profile.read_stored_profile(session, company_id)
  return None if profile is None else {"id": profile.id, "version": profile.version}


def capability_inputs_from_entitlements(company: Mapping[str, Any], entitlements: Mapping[str, Any]) -> dict[str, Any]:
  """capabilities.ts capabilityInputsFromEntitlements over the layout's company fields (jurisdiction, ledgerCurrency,
  entityType, paysSalaries, profileId, profileVersion) and getCompanyEntitlements' wire shape. The inputs come back as
  a mapping of the resolver's fields, so the layout can spread openObligations into them."""
  inputs = resolver.capability_inputs_from_entitlements(
    resolver.CompanyRow(
      jurisdiction=company.get("jurisdiction"),
      entity_type=company.get("entityType"),
      pays_salaries=company.get("paysSalaries"),
      ledger_currency=company.get("ledgerCurrency"),
      profile_id=company.get("profileId"),
      profile_version=company.get("profileVersion"),
    ),
    resolver.EntitlementsRead(
      capabilities=list(entitlements.get("capabilities") or []),
      entitled_capabilities=entitlements.get("entitledCapabilities"),
      disabled_config_keys=entitlements.get("disabledConfigKeys"),
      enabled_config_keys=entitlements.get("enabledConfigKeys"),
    ),
  )
  return {name: getattr(inputs, name) for name in _INPUT_FIELDS}


def resolve_capabilities(inputs: Mapping[str, Any]) -> resolver.CompanyCapabilities:
  """capabilities.ts resolveCapabilities, over capability_inputs_from_entitlements' mapping (with `openObligations`
  spread in by the layout's second pass)."""
  base = resolver.CapabilityInputs(**{name: inputs[name] for name in _INPUT_FIELDS})
  if "openObligations" in inputs:
    base = replace(base, open_obligations=inputs["openObligations"])
  return resolver.resolve_capabilities(base)


def switched_off_package_ids(capabilities: resolver.CompanyCapabilities) -> list[str]:
  """capabilities.ts switchedOffPackageIds."""
  return list(resolver.switched_off_package_ids(capabilities))


def capability_surface(capabilities: resolver.CompanyCapabilities) -> dict[str, list[str]]:
  """capabilities.ts capabilitySurface: {hidden, notForLegalForm} module ids."""
  surface = resolver.capability_surface(capabilities)
  return {"hidden": list(surface["hidden"]), "notForLegalForm": list(surface["notForLegalForm"])}


def capability_surface_without_company(entity_type: Any) -> dict[str, list[str]]:
  """capabilities.ts capabilitySurfaceWithoutCompany."""
  surface = resolver.capability_surface_without_company(entity_type)
  return {"hidden": list(surface["hidden"]), "notForLegalForm": list(surface["notForLegalForm"])}


async def load_open_obligations(session: AsyncSession, company_id: UUID, package_ids: Sequence[str]) -> dict[str, list[str]]:
  """obligations.ts loadOpenObligations: the open obligations of the switched-off packages."""
  found = await obligations.load_open_obligations(session, company_id, list(package_ids))  # type: ignore[arg-type]
  return {package_id: list(codes) for package_id, codes in found.items()}
