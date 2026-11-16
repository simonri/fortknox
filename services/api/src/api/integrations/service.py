"""Integration (former extension) services. Stubs for the parts other modules need before integrations_core is
ported (PLAN 4.10)."""

from typing import TypedDict

from api.common.port_stub import PortStub


class ExtensionNavItem(TypedDict):
  """One sidebar entry of getExtensionNavItems: an extension workspace's quick action."""

  href: str
  label: str
  icon: str


def get_extension_nav_items() -> list[ExtensionNavItem]:
  """src/lib/extensions/sectors.ts getExtensionNavItems: the registered extensions that have a workspace and a
  quickAction href, ordered by quickAction.order, as sidebar entries."""
  raise PortStub("src/lib/extensions/sectors.ts:getExtensionNavItems")
