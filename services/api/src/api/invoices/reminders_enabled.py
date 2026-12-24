"""src/lib/invoices/reminders-enabled.ts (ported early by invoicing.api.02): the product-wide kill switch for automatic
invoice reminders.

Off since May 2026 (Accounted PR #583): re-enabling automatic reminder sending is a deliberate founder decision, and
the reminder job is unscheduled (Accounted had no vercel.json cron entry since PR #559). The invoice settings UI and
the job read this one flag.
"""

REMINDERS_SENDING_ENABLED: bool = False


def reminders_active_for(company_setting: bool | None, sending_enabled: bool | None = None) -> bool:
  """Whether automatic reminders go out for a company: the kill switch AND the per-company toggle (only
  an explicit true counts as on, like the opt-in default of migration 20261025084600)."""
  enabled = REMINDERS_SENDING_ENABLED if sending_enabled is None else sending_enabled
  return enabled and company_setting is True
