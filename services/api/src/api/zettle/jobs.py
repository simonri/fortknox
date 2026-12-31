"""`zettle.orders` (30 3 * * *): the nightly purchase sync for connections that opted in (transaction_sync_enabled), port of
src/app/api/extensions/zettle/orders/cron/route.ts. It upserts each connected organisation's paid purchases and refunds into
webshop_orders. The run itself is api.webshop_orders.order_cron. Not retried, as Vercel's crons were not."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.entitlement_keys import CAPABILITY
from api.logging import Logger
from api.webshop_orders.cron_run import run_order_cron
from api.webshop_orders.order_cron import OrderSyncSummary, WebshopOrderCronSpec
from api.worker import TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger
from api.zettle import credentials, order_sync


async def _sync(session: AsyncSession, connection: dict[str, Any], log: Logger, deadline_ms: int) -> OrderSyncSummary:
  return await order_sync.sync_zettle_purchases(session, connection, log, deadline_ms)


def order_cron_spec() -> WebshopOrderCronSpec:
  return WebshopOrderCronSpec(
    extension_id="zettle",
    label="Zettle",
    table="zettle_connections",
    capability=CAPABILITY.zettle_sync,
    is_configured=credentials.is_zettle_configured,
    sync=_sync,
  )


async def run_orders_cron() -> dict[str, Any]:
  return await run_order_cron("cron.zettle_order_sync", order_cron_spec())


@actor(actor_name="zettle.orders", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("30 3 * * *"))
async def zettle_orders() -> dict[str, Any]:
  return await run_orders_cron()
