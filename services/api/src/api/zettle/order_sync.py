"""The Zettle purchase and refund sync (src/extensions/general/zettle/lib/order-sync.ts).

Stub (PLAN 4.10): part 2 of webshops.api.04 ports the sync. Needed by webshops.api.01. Ported here for the routes: the summary."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger
from api.webshop_orders.order_cron import OrderSyncSummary


@dataclass(slots=True)
class ZettleSyncSummary(OrderSyncSummary):
  fetched: int = 0
  refunds_fetched: int = 0
  unchanged: int = 0
  frozen_flagged: int = 0
  cross_marked: int = 0
  needs_review: int = 0
  """Sales imported unbookable (is_paid false) because the row model cannot express them yet."""
  skipped_unsupported: int = 0
  """Refunds of such sales, not imported at all."""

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
      "needsReview": self.needs_review,
      "skippedUnsupported": self.skipped_unsupported,
      **({"deadlineReached": True} if self.deadline_reached else {}),
      **({"revoked": True} if self.revoked else {}),
      **({"locked": True} if self.locked else {}),
    }


async def sync_zettle_purchases(
  session: AsyncSession, connection: dict[str, Any], log: Logger | None = None, deadline_ms: float | None = None
) -> ZettleSyncSummary:
  raise PortStub("src/extensions/general/zettle/lib/order-sync.ts:syncZettlePurchases")
