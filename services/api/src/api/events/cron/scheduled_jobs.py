"""Every scheduled job with the time limit its route declares (port of src/lib/cron/scheduled-jobs.generated.ts).

Accounted generated this list from the `crons` array of vercel.json and each route's maxDuration. Fortknox's jobs are
Dramatiq actors on APScheduler triggers (PLAN 4.5), but the run ledger (cron_runs.path) and the watch job (api.events.cron.
watch) know a job by Accounted's scheduled path, so the list keeps those paths as its keys, in vercel.json's order.
tests/events/test_cron_schedule.py checks each entry against the manifest's crons.csv.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ScheduledJob:
  path: str
  """The scheduled path, e.g. /api/payments/orders/status/cron."""
  schedule: str
  """Five-field cron expression, UTC."""
  max_duration_seconds: int
  """The route's maxDuration: the platform killed a run that passed it (the actor's time limit in Fortknox)."""


SCHEDULED_JOBS: tuple[ScheduledJob, ...] = (
  ScheduledJob("/api/import/sie/invariants/cron", "15 4 * * 1", 300),
  ScheduledJob("/api/import/sie/worker/cron", "* * * * *", 300),
  ScheduledJob("/api/deadlines/status/cron", "0 6 * * *", 300),
  ScheduledJob("/api/invoices/recurring/cron", "0 * * * *", 300),
  ScheduledJob("/api/settings/booking-templates/sync/cron", "30 4 * * *", 60),
  ScheduledJob("/api/tax-deadlines/cron", "0 0 * * *", 300),
  ScheduledJob("/api/extensions/enable-banking/sync/cron", "0 * * * *", 300),
  ScheduledJob("/api/extensions/enable-banking/health-probe/cron", "30 4 * * *", 300),
  ScheduledJob("/api/extensions/tic/budget/cron", "20 6 * * *", 300),
  ScheduledJob("/api/bank/open-payments/sync/cron", "*/10 * * * *", 300),
  ScheduledJob("/api/bank/open-payments/switch-reminders/cron", "30 6 * * *", 300),
  ScheduledJob("/api/bank/open-payments/unended-consents/cron", "5 4 * * *", 300),
  ScheduledJob("/api/extensions/stripe/transactions/cron", "30 3 * * *", 300),
  ScheduledJob("/api/extensions/woocommerce/orders/cron", "45 3 * * *", 300),
  ScheduledJob("/api/extensions/shopify/orders/cron", "15 3 * * *", 300),
  ScheduledJob("/api/extensions/zettle/orders/cron", "30 3 * * *", 300),
  ScheduledJob("/api/pos-sales/cron", "25 * * * *", 300),
  ScheduledJob("/api/documents/verify/cron", "0 3 * * *", 300),
  ScheduledJob("/api/documents/reanchor/cron", "30 3 * * *", 120),
  ScheduledJob("/api/sandbox/cleanup/cron", "0 4 * * *", 300),
  ScheduledJob("/api/events/cleanup/cron", "0 2 * * *", 300),
  ScheduledJob("/api/permissions/shadow-log/cleanup/cron", "15 2 * * *", 300),
  ScheduledJob("/api/events/dispatch/cron", "* * * * *", 60),
  ScheduledJob("/api/extensions/cloud-backup/auto-sync/cron", "0 * * * *", 300),
  ScheduledJob("/api/idempotency/cleanup/cron", "30 * * * *", 300),
  ScheduledJob("/api/pending-operations/expire/cron", "30 2 * * *", 300),
  ScheduledJob("/api/extensions/skatteverket/ombud/sync/cron", "50 * * * *", 60),
  ScheduledJob("/api/extensions/skatteverket/skattekonto/sync/cron", "0 * * * *", 120),
  ScheduledJob("/api/extensions/skatteverket/agi/kvittenser/cron", "*/15 * * * *", 60),
  ScheduledJob("/api/extensions/skatteverket/vat/kvittenser/cron", "30 */2 * * *", 60),
  ScheduledJob("/api/webhooks/dispatch/cron", "* * * * *", 300),
  ScheduledJob("/api/extensions/whatsapp-inbox/sweep/cron", "* * * * *", 300),
  ScheduledJob("/api/extensions/whatsapp-inbox/retention/cron", "15 4 * * *", 300),
  ScheduledJob("/api/extensions/invoice-inbox/sweep/cron", "*/2 * * * *", 300),
  ScheduledJob("/api/extensions/invoice-inbox/underlag-reconcile/cron", "45 5 * * *", 300),
  ScheduledJob("/api/extensions/arcim-migration/worker/cron", "* * * * *", 300),
  ScheduledJob("/api/extensions/arcim-migration/document-import/cron", "* * * * *", 800),
  ScheduledJob("/api/extensions/arcim-migration/complete-invoice-lines/cron", "20 * * * *", 300),
  ScheduledJob("/api/extensions/arcim-migration/cleanup/cron", "*/5 * * * *", 300),
  ScheduledJob("/api/extensions/arcim-migration/register-repair/cron", "*/5 * * * *", 300),
  ScheduledJob("/api/extensions/arcim-migration/fortnox-topup/cron", "0 2,4 * * *", 800),
  ScheduledJob("/api/bookkeeping/accruals/post-due/cron", "15 5 * * *", 300),
  ScheduledJob("/api/bookkeeping/auto-lock/cron", "40 1 * * *", 300),
  ScheduledJob("/api/receipt-hunt/cron", "30 5 * * *", 300),
  ScheduledJob("/api/peppol/inbound/cron", "*/10 * * * *", 300),
  ScheduledJob("/api/digital-mailboxes/cron", "3-59/10 * * * *", 300),
  ScheduledJob("/api/billing/usage/cron", "0 6 1 * *", 300),
  ScheduledJob("/api/agent/categorize/cron", "*/10 * * * *", 300),
  ScheduledJob("/api/peppol/outbound/status/cron", "5,20,35,50 * * * *", 300),
  ScheduledJob("/api/peppol/daily-report/cron", "0 5 * * *", 300),
  ScheduledJob("/api/payments/orders/status/cron", "*/15 * * * *", 300),
  ScheduledJob("/api/parties/resolver/cron", "45 5 * * *", 300),
  ScheduledJob("/api/vendor-logos/cron", "20 * * * *", 300),
  ScheduledJob("/api/documents/read/cron", "*/5 * * * *", 300),
  ScheduledJob("/api/documents/classify/cron", "2-59/5 * * * *", 300),
  ScheduledJob("/api/documents/jobs/cron", "* * * * *", 300),
  ScheduledJob("/api/arkiv/derive/cron", "40 4 * * *", 300),
  ScheduledJob("/api/arkiv/lint/cron", "10 5 * * *", 300),
  ScheduledJob("/api/community/sync/cron", "23 * * * *", 60),
  ScheduledJob("/api/collections/sync/cron", "*/10 * * * *", 300),
  ScheduledJob("/api/collections/ladder/cron", "15 6 * * *", 300),
  ScheduledJob("/api/reminders/batch/cron", "45 6 * * *", 300),
  ScheduledJob("/api/reports/ledger-account-days/build/cron", "*/10 * * * *", 60),
  ScheduledJob("/api/supplier-invoices/attest-mail/cron", "*/5 * * * *", 300),
  ScheduledJob("/api/supplier-invoices/attest-mail/follow-up/cron", "15 6 * * *", 300),
  ScheduledJob("/api/health/cron-runs/cron", "7-59/10 * * * *", 60),
)
