"""Port of src/lib/collections/registry.ts (early, for invoicing.api.15's adapters): which collections adapter serves a company.
The one whose route equals the company's connection row (`collection_connections.route`), set once when the row is created
(choose_collections_route). Never a company-wide or installation-wide switch, so a sandbox company on the fake and a real
company on Connect can live side by side.

Registration is explicit (collections_adapters.ensure_collections_adapters): the fake is always available, the Connect
adapter only when this installation has a connector key. A 'connect' row on an installation without one resolves to None and
the capability reports itself unavailable; it never falls back to the fake.
"""

from api.invoices.collections_port import CollectionsAdapter, CollectionsRoute

_adapters: dict[CollectionsRoute, CollectionsAdapter] = {}


def register_collections_adapter(adapter: CollectionsAdapter) -> None:
  _adapters[adapter.route] = adapter


def get_registered_collections_adapter(route: CollectionsRoute) -> CollectionsAdapter | None:
  return _adapters.get(route)


def resolve_collections_adapter(route: CollectionsRoute) -> CollectionsAdapter | None:
  """The adapter for a connection row's route, or None when it has none on this installation."""
  return get_registered_collections_adapter(route)


def choose_collections_route(*, sandbox: bool, fake_adapter_requested: bool) -> CollectionsRoute:
  """The route a NEW connection row gets. 'fake' for a sandbox company (it must never reach a real provider) and for local
  development that asked for it, never in production; 'connect' otherwise. Stored on the row and never re-decided."""
  return "fake" if sandbox or fake_adapter_requested else "connect"


def reset_collections_adapters_for_tests() -> None:
  _adapters.clear()
