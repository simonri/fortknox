"""`woocommerce.orders` (45 3 * * *): the nightly order sync for connections that opted in (transaction_sync_enabled),
port of src/app/api/extensions/woocommerce/orders/cron/route.ts. It upserts each connected store's orders and refunds into
webshop_orders. The run itself is api.webshop_orders.order_cron. Not retried, as Vercel's crons were not."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.entitlement_keys import CAPABILITY
from api.logging import Logger
from api.webshop_orders.cron_run import run_order_cron
from api.webshop_orders.order_cron import OrderSyncSummary, WebshopOrderCronSpec
from api.woocommerce import connect, credentials, order_sync
from api.worker import TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger


async def _sweep(session: AsyncSession, log: Logger) -> None:
  """Hygiene first: park handshakes nobody completed and wipe their staged keys. A pending row never syncs (every
  consumer selects 'active'), so a failure here is logged, not fatal."""
  sweep = await connect.expire_stale_handshakes(session)
  if sweep.error is not None:
    log.error("failed to expire stale woocommerce handshakes", code=sweep.error["code"], message=sweep.error["message"])
  elif sweep.expired > 0:
    log.info("expired stale woocommerce handshakes", expired=sweep.expired)


async def _sync(session: AsyncSession, connection: dict[str, Any], log: Logger, deadline_ms: int) -> OrderSyncSummary:
  return await order_sync.sync_woocommerce_orders(session, connection, log, deadline_ms)


def order_cron_spec() -> WebshopOrderCronSpec:
  return WebshopOrderCronSpec(
    extension_id="woocommerce",
    label="WooCommerce",
    table="woocommerce_connections",
    capability=CAPABILITY.woocommerce_sync,
    is_configured=credentials.is_woocommerce_configured,
    sync=_sync,
    before_sync=_sweep,
  )


async def run_orders_cron() -> dict[str, Any]:
  return await run_order_cron("cron.woocommerce_order_sync", order_cron_spec())


@actor(actor_name="woocommerce.orders", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("45 3 * * *"))
async def woocommerce_orders() -> dict[str, Any]:
  return await run_orders_cron()
