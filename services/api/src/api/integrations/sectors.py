"""Extension definitions (port of src/lib/extensions/sectors.ts).

Definitions come from the enabled set (api.integrations.catalog, Accounted's generated file controlled by
extensions.config.json), grouped by the manifest's sector slug, which is also the first URL segment of
/extensions/<sector>/<slug> and /e/<sector>/<slug>. The TS read them once at module load; here they are read from the
settings at call time.
"""

from typing import TypedDict

from api.companies.entitlement_keys import CapabilityKey, required_capability_for_extension
from api.integrations.catalog import extension_definitions, workspace_keys
from api.integrations.types import ExtensionDefinition


def get_all_extensions() -> list[ExtensionDefinition]:
  return [e for definitions in extension_definitions().values() for e in definitions]


def get_extension_definition(sector_slug: str, extension_slug: str) -> ExtensionDefinition | None:
  return next((e for e in get_all_extensions() if e["sector"] == sector_slug and e["slug"] == extension_slug), None)


def required_capability_for_extension_id(extension_id: str) -> CapabilityKey | None:
  """Paid capability an extension requires, resolved by its registry id (== slug). The API-route dispatcher keys off
  this so a paid extension is gated at the request chokepoint, reusing the same EXTENSION_REQUIRED_CAPABILITY map
  that hides its sidebar item and blocks its page (api.companies.entitlement_keys)."""
  ext = next((e for e in get_all_extensions() if e["slug"] == extension_id), None)
  return required_capability_for_extension(ext["sector"], ext["slug"]) if ext is not None else None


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
