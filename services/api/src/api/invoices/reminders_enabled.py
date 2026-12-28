"""src/lib/invoices/reminders-enabled.ts (ported early by invoicing.api.02): the product-wide switch for automatic invoice
reminders.

Off unless REMINDERS_SENDING_ENABLED is exactly "true" (Accounted's NEXT_PUBLIC_REMINDERS_SENDING_ENABLED), an operator's
decision. While it is off everything stays dark: no batch is gathered, nothing sends, no turn-on offer shows. Each company
still turns reminders on itself, and its batches wait for approval.

A sender must be idempotent per (invoice, reminder level), decide how to treat the backlog of long-overdue and imported
invoices, skip the invoices the collections provider pursues and start switched off for every company (accounted#104).
"""

from api.common.public_flags import flag_enabled
from api.settings import settings


def reminders_sending_enabled() -> bool:
  return flag_enabled(settings.REMINDERS_SENDING_ENABLED)


def reminders_active_for(company_setting: bool | None, sending_enabled: bool | None = None) -> bool:
  """Whether automatic reminders go out for a company: the product-wide switch AND the per-company toggle (only an explicit
  true counts as on, like the opt-in default of migration 20261025084600). Every surface that says reminders are sent after
  N days reads this, never the company setting alone (crm#95)."""
  enabled = reminders_sending_enabled() if sending_enabled is None else sending_enabled
  return enabled and company_setting is True
