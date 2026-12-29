"""The WooCommerce REST client (src/extensions/general/woocommerce/lib/api-client.ts).

Stub (PLAN 4.10): webshops.api.03 ports the file. Ported here, for the handshake callback (webshops.api.01): the error it
raises and its codes, which probe_failure.py reads."""

from dataclasses import dataclass
from typing import Any

from api.common.port_stub import PortStub

STORE_FIREWALL_CODE = "accounted_store_firewall"
"""Something in front of WooCommerce (WAF, security plugin, host protection) refused the request."""
INVALID_STORE_URL_CODE = "accounted_invalid_store_url"
UNSAFE_STORE_URL_CODE = "accounted_unsafe_store_url"


class WooCommerceApiError(Exception):
  """`status` is the HTTP status, or 0 for network-level failures; `woo_code` the WooCommerce error code, if any.
  `diagnostics` (WooErrorDiagnostics: bodyKind, server, cfRay, cfMitigated, htmlTitle, guardReason, queryAuth) says what
  the error response looked like; never the credentials or the request URL."""

  def __init__(self, message: str, status: int, woo_code: str | None = None, diagnostics: dict[str, Any] | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.status = status
    self.woo_code = woo_code
    self.diagnostics = diagnostics or {}


@dataclass(frozen=True, slots=True)
class WooCredentials:
  store_url: str
  consumer_key: str
  consumer_secret: str


@dataclass(frozen=True, slots=True)
class WooStoreInfo:
  name: str | None
  currency: str | None
  prices_include_tax: bool | None
  wc_version: str | None


async def test_connection_and_fetch_store_info(creds: WooCredentials) -> WooStoreInfo:
  """testConnectionAndFetchStoreInfo: verify the credentials and read the store's metadata."""
  raise PortStub("src/extensions/general/woocommerce/lib/api-client.ts:testConnectionAndFetchStoreInfo")
