"""The WooCommerce order and refund sync (src/extensions/general/woocommerce/lib/order-sync.ts).

Stub (PLAN 4.10): webshops.api.04 ports the file. Needed by webshops.api.01."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger
from api.webshop_orders.order_cron import OrderSyncSummary


async def sync_woocommerce_orders(session: AsyncSession, connection: dict[str, Any], log: Logger, deadline_ms: int) -> OrderSyncSummary:
  raise PortStub("src/extensions/general/woocommerce/lib/order-sync.ts:syncWooCommerceOrders")
