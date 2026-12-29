"""The Shopify order and refund sync (src/extensions/general/shopify/lib/order-sync.ts).

Stub (PLAN 4.10): part 2 of webshops.api.02 ports the file. Needed by the nightly cron (jobs.py) and the feed routes
(extension.py), which read the summary below."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger
from api.webshop_orders.order_cron import OrderSyncSummary


@dataclass(slots=True)
class ShopifySyncSummary(OrderSyncSummary):
  fetched: int = 0
  """Orders listed from the store (all statuses in the window)."""
  refunds_fetched: int = 0
  """Refund objects seen on qualifying orders in the window."""
  unchanged: int = 0
  frozen_flagged: int = 0
  cross_marked: int = 0
  shipping_country_withheld: bool = False
  """The store withheld addresses (shipping and billing) from the app: this run's rows carry no country. The name predates the
  billing fallback and stays: the panel reads it over the wire."""

  def to_wire(self) -> dict[str, Any]:
    """The summary as the manual routes answer it: the flags only when they are set."""
    return {
      "fetched": self.fetched,
      "refundsFetched": self.refunds_fetched,
      "inserted": self.inserted,
      "updated": self.updated,
      "unchanged": self.unchanged,
      "frozenFlagged": self.frozen_flagged,
      "crossMarked": self.cross_marked,
      "errors": self.errors,
      **({"deadlineReached": True} if self.deadline_reached else {}),
      **({"revoked": True} if self.revoked else {}),
      **({"shippingCountryWithheld": True} if self.shipping_country_withheld else {}),
    }


async def sync_shopify_orders(
  session: AsyncSession, connection: dict[str, Any], log: Logger | None = None, deadline_ms: float | None = None
) -> ShopifySyncSummary:
  raise PortStub("src/extensions/general/shopify/lib/order-sync.ts:syncShopifyOrders")
