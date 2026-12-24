"""The bodies of the bank feed and bank payment crons (PLAN 4.5; ports of src/app/api/bank/open-payments/{sync,
switch-reminders,unended-consents}/cron/route.ts and src/app/api/payments/orders/status/cron/route.ts, banking.api.10).

`transactions.payment_orders_status` (*/15 * * * *) is an actor. The other three run a library that is ported but asks
bank_feed_connect for the installation's adapter, and mcp's ais_connector_mode under it is still a PortStub. So each of
those schedules keeps its placeholder (api.worker.cron_placeholders). The chunk that ports the last stub declares the
actor on the placeholder's name and schedule, deletes the placeholder row and closes the `crons` row:

  transactions.open_payments_sync                run_open_payments_sync                mcp: ais_connector_mode,
                                                                                       call_connector_operation
  transactions.open_payments_switch_reminders    run_open_payments_switch_reminders    mcp: ais_connector_mode; channels:
                                                                                       resolve_company_admin_emails
  transactions.open_payments_unended_consents    run_open_payments_unended_consents    mcp: ais_connector_mode,
                                                                                       call_connector_operation

No CRON_SECRET and no maxDuration: a run is an actor, its JSON summary the return value. Cross-company by design.
"""

from datetime import UTC, datetime
from typing import Any

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.common.run_budget import run_budget
from api.transactions import bank_feed_cron, bank_feed_switch_notifications, bank_feed_unended_consents
from api.transactions.payments import order_outcome_notify, order_sync, order_verification_sweep
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor

# Three passes share the run's 300 s, each with its own end counted from the start of the run. The status sync may start a
# read and the cancel after it (30 s each) at its last moment; the debit sweeps call no bank; the verification sweep's last
# call still ends inside the run.
STATUS_SYNC_BUDGET_MS = 180_000
DEBIT_SWEEP_BUDGET_MS = 225_000
VERIFICATION_SWEEP_BUDGET_MS = 240_000


@with_cron_context("cron.open_payments_bank_sync")
async def run_open_payments_sync(ctx: CronContext) -> dict[str, Any]:
  with db_context(DBContext(actor_type="cron", actor_label="cron.open_payments_bank_sync")):
    result = await bank_feed_cron.run_open_payments_cron(AsyncSessionMaker, ctx.log, started_at=ctx.started_at)
  ctx.log.info("open payments bank sync summary", **result)
  return result


@with_cron_context("cron.open_payments_switch_reminders")
async def run_open_payments_switch_reminders(ctx: CronContext) -> dict[str, Any]:
  with db_context(DBContext(actor_type="cron", actor_label="cron.open_payments_switch_reminders")):
    result = await bank_feed_switch_notifications.run_bank_switch_reminder_cron(AsyncSessionMaker, ctx.log, started_at=ctx.started_at)
  ctx.log.info("bank switch reminders summary", **result)
  return result


@with_cron_context("cron.open_payments_unended_consents")
async def run_open_payments_unended_consents(ctx: CronContext) -> dict[str, Any]:
  with db_context(DBContext(actor_type="cron", actor_label="cron.open_payments_unended_consents")):
    result = await bank_feed_unended_consents.run_unended_consent_cron(AsyncSessionMaker, ctx.log)
  if result.get("skipped"):
    ctx.log.info("open payments unended consents skipped: no connector key", **result)
  else:
    ctx.log.info("open payments unended consents summary", **result)
  return result


@with_cron_context("cron.payment_order_status")
async def run_payment_orders_status(ctx: CronContext) -> dict[str, Any]:
  """The status sync, then the failed-payment mails, then the verification sweep. Mails that cannot run never cost the
  statuses or the sweep."""
  with db_context(DBContext(actor_type="cron", actor_label="cron.payment_order_status")):
    result = await order_sync.sync_payment_order_statuses(
      AsyncSessionMaker, ctx.log, run_budget(ctx.started_at, STATUS_SYNC_BUDGET_MS), run_budget(ctx.started_at, DEBIT_SWEEP_BUDGET_MS)
    )
    ctx.log.info("payment order status sync done", **result)
    failed_payment_mails: dict[str, Any]
    try:
      failed_payment_mails = await order_outcome_notify.notify_failed_payments(AsyncSessionMaker, ctx.log)
      ctx.log.info("payment failed mails done", **failed_payment_mails)
    except Exception as e:
      failed_payment_mails = {"error": True}
      ctx.log.error("payment failed mails could not run", error=repr(e))  # noqa: TRY400 - logged as the TS log.error did
    verifications = await order_verification_sweep.sweep_payment_verifications(
      AsyncSessionMaker, ctx.log, datetime.now(UTC), run_budget(ctx.started_at, VERIFICATION_SWEEP_BUDGET_MS)
    )
    ctx.log.info("payments verification sweep done", **verifications)
  return {**result, "failedPaymentMails": failed_payment_mails, "verifications": verifications}


@actor(
  actor_name="transactions.payment_orders_status",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("*/15 * * * *", timezone=UTC),
  max_retries=0,
)
async def transactions_payment_orders_status() -> None:
  await run_payment_orders_status()
