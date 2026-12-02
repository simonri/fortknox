"""The cron table's placeholders: every scheduled job of Accounted (docs/port/manifest/crons.csv) whose module has not
landed yet, wired to its Fortknox schedule now (PLAN 4.5, task 0.6).

Each row becomes a Dramatiq actor with the row's cron trigger whose body raises `PortStub(<TS source>)`. The stub is
registered in docs/port/manifest/stubs/events.csv as `api.worker.cron_placeholders.<function>` with the owning module.
When the owner ports the job it:

1. adds its real actor, with the same `actor_name` and schedule, in its own `jobs.py` (imported from `api/jobs.py`);
2. deletes the row here, so the actor is declared once (tests/events/test_cron_table.py fails on a duplicate);
3. closes the stub with a `stubs` row and the cron with a `crons` row (`replaced`, the actor name) in its status file.

Schedules are UTC: Vercel crons (vercel.json) and pg_cron both run in UTC, as the three ported crons (events.cleanup,
webhooks.dispatch, idempotency.cleanup) already do (DECISIONS 2026-11-15, events gate). Day-of-week numbers are read
as crontab's (0 or 7 Sunday, 1 Monday), not APScheduler's (0 Monday): `crontab_trigger` converts them to names.

Placeholders never retry (`max_retries=0`): a per-minute placeholder that retried would fill the queue with failures
that can never succeed until the owner lands.
"""

import re
from dataclasses import dataclass
from datetime import UTC

from api.common.port_stub import PortStub
from api.worker import CronTrigger, TaskPriority, actor

_DOW_NAMES = ("sun", "mon", "tue", "wed", "thu", "fri", "sat", "sun")


def crontab_trigger(expr: str) -> CronTrigger:
  """A UTC CronTrigger from a standard 5-field crontab, with crontab day-of-week numbering."""
  minute, hour, day, month, dow = expr.split()
  dow = re.sub(r"\b[0-7]\b", lambda m: _DOW_NAMES[int(m.group())], dow) if not dow.startswith("*") else dow
  return CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week=dow, timezone=UTC)


@dataclass(frozen=True, slots=True)
class CronPlaceholder:
  path: str
  """The crons.csv key: the Accounted cron route, or the pg_cron command."""
  schedule: str
  module: str
  actor_name: str
  ts_source: str

  @property
  def function_name(self) -> str:
    return self.actor_name.replace(".", "_")


def _route(path: str, schedule: str, module: str, actor_name: str) -> CronPlaceholder:
  return CronPlaceholder(path, schedule, module, actor_name, f"src/app{path}/route.ts:GET")


CRON_PLACEHOLDERS: tuple[CronPlaceholder, ...] = (
  _route("/api/import/sie/invariants/cron", "15 4 * * 1", "import_export", "sie.invariants"),
  _route("/api/import/sie/worker/cron", "* * * * *", "import_export", "sie.worker"),
  _route("/api/deadlines/status/cron", "0 6 * * *", "tax", "deadlines.status"),
  _route("/api/tax-deadlines/cron", "0 0 * * *", "tax", "deadlines.tax_deadlines"),
  _route("/api/extensions/enable-banking/sync/cron", "0 * * * *", "banking", "open_banking.sync"),
  _route("/api/extensions/stripe/transactions/cron", "30 3 * * *", "webshops", "stripe_payments.transactions"),
  _route("/api/extensions/woocommerce/orders/cron", "45 3 * * *", "webshops", "woocommerce.orders"),
  _route("/api/extensions/shopify/orders/cron", "15 3 * * *", "webshops", "shopify.orders"),
  _route("/api/extensions/zettle/orders/cron", "30 3 * * *", "webshops", "zettle.orders"),
  _route("/api/sandbox/cleanup/cron", "0 4 * * *", "onboarding", "onboarding.sandbox_cleanup"),
  _route("/api/extensions/cloud-backup/auto-sync/cron", "0 * * * *", "import_export", "backup.auto_sync"),
  _route("/api/pending-operations/expire/cron", "30 2 * * *", "agent", "operations.expire_pending"),
  _route("/api/extensions/skatteverket/ombud/sync/cron", "50 * * * *", "skatteverket", "skatteverket.ombud_sync"),
  _route("/api/extensions/skatteverket/skattekonto/sync/cron", "0 * * * *", "skatteverket", "skatteverket.skattekonto_sync"),
  _route("/api/extensions/skatteverket/agi/kvittenser/cron", "*/15 * * * *", "skatteverket", "skatteverket.agi_kvittenser"),
  _route("/api/extensions/skatteverket/vat/kvittenser/cron", "30 */2 * * *", "skatteverket", "skatteverket.vat_kvittenser"),
  _route("/api/extensions/whatsapp-inbox/sweep/cron", "* * * * *", "channels", "whatsapp.inbox_sweep"),
  _route("/api/extensions/whatsapp-inbox/retention/cron", "15 4 * * *", "channels", "whatsapp.inbox_retention"),
  _route("/api/extensions/arcim-migration/worker/cron", "* * * * *", "import_export", "migration_providers.arcim_worker"),
  _route("/api/extensions/arcim-migration/complete-invoice-lines/cron", "20 * * * *", "import_export", "migration_providers.arcim_complete_invoice_lines"),
  _route("/api/extensions/arcim-migration/cleanup/cron", "*/5 * * * *", "import_export", "migration_providers.arcim_cleanup"),
  _route("/api/peppol/inbound/cron", "*/10 * * * *", "peppol", "peppol.inbound"),
  _route("/api/agent/categorize/cron", "*/10 * * * *", "agent", "agent.categorize"),
  _route("/api/peppol/outbound/status/cron", "5,20,35,50 * * * *", "peppol", "peppol.outbound_status"),
  _route("/api/arkiv/derive/cron", "40 4 * * *", "arkiv", "arkiv.derive"),
  _route("/api/arkiv/lint/cron", "10 5 * * *", "arkiv", "arkiv.lint"),
  _route("/api/community/sync/cron", "23 * * * *", "agent", "agent.community_sync"),
  _route("/api/bank/open-payments/switch-reminders/cron", "30 6 * * *", "banking", "transactions.open_payments_switch_reminders"),
  _route("/api/bank/open-payments/sync/cron", "*/10 * * * *", "banking", "transactions.open_payments_sync"),
  _route("/api/bank/open-payments/unended-consents/cron", "5 4 * * *", "banking", "transactions.open_payments_unended_consents"),
  _route("/api/billing/usage/cron", "0 6 1 * *", "billing", "billing.usage"),
  _route("/api/bookkeeping/auto-lock/cron", "40 1 * * *", "bookkeeping", "bookkeeping.auto_lock"),
  _route("/api/collections/ladder/cron", "15 6 * * *", "invoicing", "invoices.collections_ladder"),
  _route("/api/collections/sync/cron", "*/10 * * * *", "invoicing", "invoices.collections_sync"),
  _route("/api/digital-mailboxes/cron", "3-59/10 * * * *", "channels", "notifications.digital_mailboxes"),
  _route("/api/events/dispatch/cron", "* * * * *", "events", "events.dispatch"),
  _route("/api/extensions/arcim-migration/document-import/cron", "* * * * *", "import_export", "migration_providers.arcim_document_import"),
  _route("/api/extensions/arcim-migration/fortnox-topup/cron", "0 2,4 * * *", "import_export", "migration_providers.arcim_fortnox_topup"),
  _route("/api/extensions/arcim-migration/register-repair/cron", "*/5 * * * *", "import_export", "migration_providers.arcim_register_repair"),
  _route("/api/extensions/tic/budget/cron", "20 6 * * *", "company_lookup", "company_lookup.tic_budget"),
  _route("/api/health/cron-runs/cron", "7-59/10 * * * *", "platform", "common.cron_runs_watch"),
  _route("/api/payments/orders/status/cron", "*/15 * * * *", "banking", "transactions.payment_orders_status"),
  _route("/api/peppol/daily-report/cron", "0 5 * * *", "peppol", "peppol.daily_report"),
  _route("/api/permissions/shadow-log/cleanup/cron", "15 2 * * *", "tenancy", "companies.permissions_shadow_log_cleanup"),
  _route("/api/pos-sales/cron", "25 * * * *", "webshops", "webshop_orders.pos_sales"),
  _route("/api/reminders/batch/cron", "45 6 * * *", "invoicing", "invoices.reminders_batch"),
  _route("/api/reports/ledger-account-days/build/cron", "*/10 * * * *", "reports", "reports.ledger_account_days_build"),
  _route("/api/supplier-invoices/attest-mail/cron", "*/5 * * * *", "purchasing", "supplier_invoices.attest_mail"),
  _route("/api/supplier-invoices/attest-mail/follow-up/cron", "15 6 * * *", "purchasing", "supplier_invoices.attest_mail_follow_up"),
  _route("/api/vendor-logos/cron", "20 * * * *", "parties", "parties.vendor_logos"),
  CronPlaceholder(
    "SELECT public.delete_expired_rattelse_actor_names()",
    "45 3 * * *",
    "bookkeeping",
    "bookkeeping.delete_expired_rattelse_actor_names",
    "supabase/migrations/20261123180000_rattelse_actor_names.sql:delete_expired_rattelse_actor_names",
  ),
)


def _declare(row: CronPlaceholder) -> None:
  async def placeholder() -> None:
    raise PortStub(row.ts_source)

  placeholder.__name__ = placeholder.__qualname__ = row.function_name
  placeholder.__module__ = __name__
  globals()[row.function_name] = actor(actor_name=row.actor_name, priority=TaskPriority.LOW, cron_trigger=crontab_trigger(row.schedule), max_retries=0)(
    placeholder
  )


for _row in CRON_PLACEHOLDERS:
  _declare(_row)
