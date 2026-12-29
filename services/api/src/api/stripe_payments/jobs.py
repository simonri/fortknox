"""`stripe_payments.transactions` (30 3 * * *): the nightly balance-transaction sync for connections that opted in
(transaction_sync_enabled), port of src/app/api/extensions/stripe/transactions/cron/route.ts. It imports the connected
Stripe balance into the transactions inbox as a bank-style feed on the 1686 cash account. The run is
api.webshop_orders.order_cron, ordered by last_balance_txn_synced_at.

Read-only against Stripe, and it never posts to the journal: rows land unbooked; booking stays a human decision.
Idempotent via the (company_id, external_id) unique index, so overlapping windows and re-runs are no-ops. A connection
Stripe reports as revoked is marked revoked here. Not retried, as Vercel's crons were not."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.entitlement_keys import CAPABILITY
from api.logging import Logger
from api.stripe_payments import connect, transaction_sync
from api.webshop_orders.cron_run import run_order_cron
from api.webshop_orders.order_cron import OrderSyncSummary, WebshopOrderCronSpec
from api.worker import TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger


async def _sync(session: AsyncSession, connection: dict[str, Any], log: Logger, deadline_ms: int) -> OrderSyncSummary:
  """The runner counts inserted rows; a feed row is imported, never updated. Its deadline is shared by every connection
  in the run: each takes its share."""
  summary = await transaction_sync.sync_stripe_balance_transactions(session, connection, log, deadline_ms, fair_share=True)
  return OrderSyncSummary(inserted=summary.imported, updated=0, errors=summary.errors, deadline_reached=summary.deadline_reached, revoked=summary.revoked)


def transaction_cron_spec() -> WebshopOrderCronSpec:
  return WebshopOrderCronSpec(
    extension_id="stripe",
    label="Stripe Connect",
    table="stripe_connections",
    cursor_column="last_balance_txn_synced_at",
    capability=CAPABILITY.stripe_payments,
    is_configured=connect.is_stripe_connect_configured,
    sync=_sync,
  )


async def run_transactions_cron() -> dict[str, Any]:
  return await run_order_cron("cron.stripe_transaction_sync", transaction_cron_spec())


@actor(actor_name="stripe_payments.transactions", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("30 3 * * *"))
async def stripe_transactions() -> dict[str, Any]:
  return await run_transactions_cron()
