"""src/lib/invoices/transports: the Peppol Access Point adapters behind api.invoices.peppol_transport. This package is
the port of transports/index.ts; the Qvalia adapter is api.invoices.transports.qvalia."""

from collections.abc import Mapping

from api.common.port_stub import PortStub
from api.invoices.peppol_transport import PeppolTransport


def register_configured_peppol_transports(env: Mapping[str, str | None] | None = None) -> list[PeppolTransport]:
  """Register the adapters the environment configures (Qvalia, and the connector transport of a self-hosted instance
  in connector mode), each once; returns the ones this call registered. Stub (PLAN 4.10): transports/index.ts with
  connector.ts is invoicing.api.13."""
  raise PortStub("src/lib/invoices/transports/index.ts:registerConfiguredPeppolTransports")
