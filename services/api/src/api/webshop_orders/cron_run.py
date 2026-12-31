"""How an integration's `jobs.py` runs the shared webshop order cron: the extension gate, the cron's database context and
a session of its own around run_webshop_order_cron (withServiceCronContext with requireExtension)."""

from typing import Any

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.webshop_orders.order_cron import WebshopOrderCronSpec, run_webshop_order_cron
from api.worker import AsyncSessionMaker


async def run_order_cron(operation: str, spec: WebshopOrderCronSpec) -> dict[str, Any]:
  @with_cron_context(operation, require_extension=spec.extension_id)
  async def wrapped(ctx: CronContext) -> dict[str, Any]:
    with db_context(DBContext(actor_type="cron", actor_label=operation)):
      async with AsyncSessionMaker() as session:
        result = await run_webshop_order_cron(session, ctx, spec)
        await session.commit()
        return result

  return await wrapped()
