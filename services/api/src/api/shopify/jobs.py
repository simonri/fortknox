"""`shopify.orders` (15 3 * * *): the nightly order sync for connections that opted in (transaction_sync_enabled), port of
src/app/api/extensions/shopify/orders/cron/route.ts. It upserts each connected store's paid orders and refunds into
webshop_orders. The run itself is api.webshop_orders.order_cron. Not retried, as Vercel's crons were not."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.entitlement_keys import CAPABILITY
from api.logging import Logger
from api.shopify import credentials, order_sync
from api.webshop_orders.cron_run import run_order_cron
from api.webshop_orders.order_cron import OrderSyncSummary, WebshopOrderCronSpec
from api.worker import TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger


async def _sync(session: AsyncSession, connection: dict[str, Any], log: Logger, deadline_ms: int) -> OrderSyncSummary:
  return await order_sync.sync_shopify_orders(session, connection, log, deadline_ms)


def order_cron_spec() -> WebshopOrderCronSpec:
  return WebshopOrderCronSpec(
    extension_id="shopify",
    label="Shopify",
    table="shopify_connections",
    capability=CAPABILITY.shopify_sync,
    is_configured=credentials.is_shopify_configured,
    sync=_sync,
  )


async def run_orders_cron() -> dict[str, Any]:
  return await run_order_cron("cron.shopify_order_sync", order_cron_spec())


@actor(actor_name="shopify.orders", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("15 3 * * *"))
async def shopify_orders() -> dict[str, Any]:
  return await run_orders_cron()
