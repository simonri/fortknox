"""The WooCommerce order and refund sync (src/extensions/general/woocommerce/lib/order-sync.ts).

Stub (PLAN 4.10): webshops.api.04 ports the file. Needed by the orders cron (webshops.api.01) and the manual sync and backfill
(webshops.api.03). Ported here for them: the summary and the store scope."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger
from api.webshop_orders.order_cron import OrderSyncSummary


@dataclass(slots=True)
class WooCommerceSyncSummary(OrderSyncSummary):
  fetched: int = 0
  """Orders listed from the store (all statuses in the window)."""
  refunds_fetched: int = 0
  """Refund objects fetched for refunded orders in the window."""
  unchanged: int = 0
  removed: int = 0
  """Rows deleted because the store now reports the order as failed."""
  frozen_flagged: int = 0
  """Booked rows whose financials drifted remotely (flagged, not touched)."""
  cross_marked: int = 0
  """Rows linked to a row the retired transactions feed already imported."""
  unknown_currency: int = 0
  """Orders skipped because their currency is not an ISO code and not the store currency's own symbol (resolve_order_currency).
  Kept apart from `errors`: syncing again does not help, the store's data has to change."""

  def to_wire(self) -> dict[str, Any]:
    """The summary as the manual routes answer it: the flags only when they are set."""
    return {
      "fetched": self.fetched,
      "refundsFetched": self.refunds_fetched,
      "inserted": self.inserted,
      "updated": self.updated,
      "unchanged": self.unchanged,
      "removed": self.removed,
      "frozenFlagged": self.frozen_flagged,
      "crossMarked": self.cross_marked,
      "unknownCurrency": self.unknown_currency,
      "errors": self.errors,
      **({"deadlineReached": True} if self.deadline_reached else {}),
      **({"revoked": True} if self.revoked else {}),
    }


def woo_store_scope(store_url: str) -> str:
  """The store as the external ids and the skipped-orders key name it: its URL without the scheme, not the connection id, so a
  reconnect keeps both."""
  return store_url.removeprefix("https://")


async def sync_woocommerce_orders(
  session: AsyncSession, connection: dict[str, Any], log: Logger | None = None, deadline_ms: float | None = None
) -> WooCommerceSyncSummary:
  raise PortStub("src/extensions/general/woocommerce/lib/order-sync.ts:syncWooCommerceOrders")
