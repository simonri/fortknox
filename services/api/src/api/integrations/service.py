"""Integration (former extension) services that other modules read.

`get_extension_nav_items` was a PortStub for web_shell's GET /dashboard/context until integrations_core landed; it now
answers from the ported sector registry (api.integrations.sectors, src/lib/extensions/sectors.ts).
"""

from api.integrations.sectors import NavItem
from api.integrations.sectors import get_extension_nav_items as _sector_nav_items

ExtensionNavItem = NavItem
"""One sidebar entry of getExtensionNavItems: an extension workspace's quick action."""


def get_extension_nav_items() -> list[ExtensionNavItem]:
  """src/lib/extensions/sectors.ts getExtensionNavItems: the registered extensions that have a workspace and a
  quickAction href, ordered by quickAction.order, as sidebar entries."""
  return _sector_nav_items()
