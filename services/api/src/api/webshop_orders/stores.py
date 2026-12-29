"""The stores a company has orders from, for the Orders page's store filter (src/lib/webshop-orders/stores.ts, ported early
by webshops.api.01)."""

from typing import Any, get_args
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.common.shared_types import WebshopPlatform
from api.logging import Logger

_log: Logger = structlog.get_logger("webshop-stores")

# A loop bound, not a cap anyone should meet: it only stops a read that cannot advance from spinning forever.
MAX_STORES_PER_PLATFORM = 500


async def list_webshop_stores(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """listWebshopStores: a distinct over (platform, store_scope), read as a loose index scan on
  idx_webshop_orders_company_store: per platform, one single-row read per store, each asking for the first store_scope
  after the last one seen. The cost follows the number of stores, never the number of orders. Raises a failed read's error."""
  stores: list[dict[str, Any]] = []
  for platform in get_args(WebshopPlatform.__value__):
    after: str | None = None
    for _ in range(MAX_STORES_PER_PLATFORM):
      read = await attempt(
        session,
        """SELECT platform, store_scope, store_label FROM webshop_orders
            WHERE company_id = CAST(:c AS uuid) AND platform = :platform AND row_type = 'order'
              AND (CAST(:after AS text) IS NULL OR store_scope > CAST(:after AS text))
            ORDER BY store_scope LIMIT 1""",
        {"c": str(company_id), "platform": platform, "after": after},
      )
      if read.error is not None:
        raise read.error
      if read.first is None:
        break
      stores.append(read.first)
      after = read.first["store_scope"]
    else:
      _log.warning("store list stopped at the loop bound", companyId=str(company_id), platform=platform, bound=MAX_STORES_PER_PLATFORM)
  return sorted(stores, key=lambda store: (store["store_scope"], store["platform"]))
