"""Port of src/lib/invoices/distribution/adapters/index.ts: the delivery adapters this installation can run."""

from api.invoices.collections_port import CollectionsRoute
from api.invoices.distribution_adapters.connector import ConnectorDeliveryAdapter
from api.invoices.distribution_adapters.fake import FakeDeliveryAdapter
from api.invoices.distribution_port import DeliveryAdapter, register_delivery_adapter, resolve_delivery_adapter
from api.mcp import service as connect


def ensure_delivery_adapters() -> None:
  """Register the adapters: the fake always, the Connect adapter when a connector key is configured. Idempotent; an adapter
  registered earlier is kept."""
  if resolve_delivery_adapter("fake") is None:
    register_delivery_adapter(FakeDeliveryAdapter())
  if resolve_delivery_adapter("connect") is None:
    upstream = connect.delivery_connector_mode()
    if upstream is not None:
      register_delivery_adapter(ConnectorDeliveryAdapter(upstream))


def delivery_adapter_for(route: CollectionsRoute) -> DeliveryAdapter | None:
  """ensure_delivery_adapters() + resolve_delivery_adapter(): what callers use, with the connection row's route."""
  ensure_delivery_adapters()
  return resolve_delivery_adapter(route)
