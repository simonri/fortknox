"""Port of src/lib/collections/adapters/index.ts: the collections adapters this installation can run."""

from collections.abc import Mapping

from api.common.port_stub import PortStub
from api.invoices.collections_adapters.connector import ConnectorCollectionsAdapter
from api.invoices.collections_adapters.fake import FakeCollectionsAdapter
from api.invoices.collections_port import CollectionsAdapter, CollectionsRoute
from api.invoices.collections_registry import get_registered_collections_adapter, register_collections_adapter, resolve_collections_adapter
from api.mcp import service as connect


def _collections_connector_mode() -> Mapping[str, str] | None:
  try:
    return connect.collections_connector_mode()
  except PortStub:
    # mcp's connector routing is not ported yet: no connector key can be configured, so no connector mode.
    return None


def ensure_collections_adapters() -> None:
  """Register the adapters: the fake always (sandbox companies and local development use it), the Connect adapter when a
  connector key is configured. Idempotent; an adapter registered earlier (a test's) is kept."""
  if get_registered_collections_adapter("fake") is None:
    register_collections_adapter(FakeCollectionsAdapter())
  if get_registered_collections_adapter("connect") is None:
    upstream = _collections_connector_mode()
    if upstream is not None:
      register_collections_adapter(ConnectorCollectionsAdapter(upstream))


def collections_adapter_for(route: CollectionsRoute) -> CollectionsAdapter | None:
  """ensure_collections_adapters() + resolve_collections_adapter(): what callers use, with the connection row's route."""
  ensure_collections_adapters()
  return resolve_collections_adapter(route)
