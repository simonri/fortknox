"""Sector & extension registry (port of src/lib/extensions/sectors.ts).

Sector shells are structural and always present. Extension definitions per sector come from the enabled set
(api.integrations.catalog, Accounted's generated file controlled by extensions.config.json). The TS built SECTORS
once at module load; here `sectors()` builds it from the settings at call time.
"""

from typing import TypedDict

from api.companies.entitlement_keys import CapabilityKey, required_capability_for_extension
from api.integrations.catalog import extension_definitions, workspace_keys
from api.integrations.types import ExtensionDefinition, Sector, SectorSlug


class _SectorShell(TypedDict):
  slug: SectorSlug
  name: str
  icon: str
  description: str


# Sector shells: structural metadata, always available.
SECTOR_SHELLS: tuple[_SectorShell, ...] = (
  {
    "slug": "general",
    "name": "Generella verktyg",
    "icon": "Layers",
    "description": "Verktyg som passar alla verksamheter",
  },
)


def sectors() -> list[Sector]:
  """SECTORS: the shells with their extensions merged from the enabled definitions."""
  definitions = extension_definitions()
  return [{**shell, "extensions": list(definitions.get(shell["slug"], []))} for shell in SECTOR_SHELLS]


def get_sector(slug: str) -> Sector | None:
  return next((s for s in sectors() if s["slug"] == slug), None)


def get_extension_definition(sector_slug: str, extension_slug: str) -> ExtensionDefinition | None:
  sector = next((s for s in sectors() if s["slug"] == sector_slug), None)
  if sector is None:
    return None
  return next((e for e in sector["extensions"] if e["slug"] == extension_slug), None)


def required_capability_for_extension_id(extension_id: str) -> CapabilityKey | None:
  """Paid capability an extension requires, resolved by its registry id (== slug). The API-route dispatcher keys off
  this so a paid extension is gated at the request chokepoint, reusing the same EXTENSION_REQUIRED_CAPABILITY map
  that hides its sidebar item and blocks its page (api.companies.entitlement_keys)."""
  ext = next((e for e in get_all_extensions() if e["slug"] == extension_id), None)
  return required_capability_for_extension(ext["sector"], ext["slug"]) if ext is not None else None


def get_all_extensions() -> list[ExtensionDefinition]:
  return [e for s in sectors() for e in s["extensions"]]


def get_extensions_by_sector(slug: str) -> list[ExtensionDefinition]:
  sector = get_sector(slug)
  return sector["extensions"] if sector is not None else []


class NavItem(TypedDict):
  href: str
  label: str
  icon: str


def get_extension_nav_items() -> list[NavItem]:
  """Extensions with a workspace and a quickAction href, for sidebar nav (sorted by quickAction.order, a stable
  sort as Array.prototype.sort is)."""
  workspaces = workspace_keys()
  with_nav = [e for e in get_all_extensions() if f"{e['sector']}/{e['slug']}" in workspaces and "quickAction" in e and e["quickAction"].get("href")]
  with_nav.sort(key=lambda e: e["quickAction"].get("order") or 0)
  return [{"href": e["quickAction"]["href"], "label": e["quickAction"]["label"], "icon": e["quickAction"]["icon"]} for e in with_nav]
