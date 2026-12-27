"""The reminder mail as the customer would get it (src/lib/reminders/preview.ts), for a person to read before turning reminders on
or sending one: rendered from the invoice's own facts with the same template the send uses. Without an invoice it shows the
company's most recent overdue invoice, else its most recent issued one. The answer link points at an example token (it opens
nothing). It also says what a pick of the invoice would do now (the policy's decision), so the invoice's dialog never offers a
send the send would skip."""

from datetime import datetime
from typing import TypedDict, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.credit_note_state import EXCLUDE_CREDIT_NOTES_SQL
from api.common.dates import add_days_iso, days_between_iso, today_iso_stockholm
from api.invoices.collections_rows import read_row
from api.invoices.email_recipients import resolve_invoice_reply_to
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.invoices.overdue import OVERDUE_INVOICE_SQL
from api.invoices.reminders_facts import load_reminder_context
from api.invoices.reminders_policy import ReminderDecision, ReminderLevel, decide_reminder, reminder_schedule
from api.invoices.reminders_templates import FINAL_REMINDER_PAY_WITHIN_DAYS, render_reminder_email
from api.mailer.brand_sender import get_base_url_for_company


class ReminderPreview(TypedDict):
  invoiceId: str
  invoiceNumber: str | None
  # The level shown: the one asked for, else the one a pick would send now (1 when it would send none).
  level: ReminderLevel
  # What a pick of this invoice would do now: remind at a level, or skip and why.
  decision: ReminderDecision
  subject: str
  html: str
  # Recipient of the real send.
  to: str | None


class NoInvoiceToPreviewError(Exception):
  """The company has no invoice to show the reminder with."""

  def __init__(self) -> None:
    super().__init__("No invoice to preview a reminder with")


async def _sample_invoice_id(session: AsyncSession, company_id: UUID, today: str) -> str | None:
  # The one overdue rule (api.invoices.overdue): a sent credit note or a proforma past its date is nothing to remind about.
  overdue = await read_row(
    session, f"SELECT id FROM invoices WHERE company_id = :c AND {OVERDUE_INVOICE_SQL} ORDER BY due_date DESC LIMIT 1", c=company_id, today=today
  )
  if overdue:
    return cast(str, overdue["id"])
  latest = await read_row(
    session,
    f"""SELECT id FROM invoices WHERE company_id = :c AND document_type = 'invoice' AND status = ANY(CAST(:statuses AS text[]))
          AND {EXCLUDE_CREDIT_NOTES_SQL}
        ORDER BY invoice_date DESC LIMIT 1""",
    c=company_id,
    statuses=[*OWED_INVOICE_STATUSES, "paid"],
  )
  return latest["id"] if latest else None


async def render_reminder_preview(
  session: AsyncSession, company_id: UUID, *, invoice_id: UUID | str | None = None, level: ReminderLevel | None = None, now: datetime
) -> ReminderPreview:
  """renderReminderPreview. Raises NoInvoiceToPreviewError or ReminderInvoiceNotFoundError."""
  today = today_iso_stockholm(now)
  shown_id = str(invoice_id) if invoice_id else await _sample_invoice_id(session, company_id, today)
  if not shown_id:
    raise NoInvoiceToPreviewError

  ctx = await load_reminder_context(session, company_id, shown_id)
  # An invoice without a customer has nobody to remind.
  if ctx.customer is None:
    raise NoInvoiceToPreviewError
  decision = decide_reminder(
    today=today,
    schedule=reminder_schedule(ctx.company),
    enabled_at=ctx.company["reminders_enabled_at"],
    invoice=ctx.facts,
    history=ctx.history,
    picked=True,
  )
  shown_level = level or (decision["level"] if decision["kind"] == "remind" else 1)
  mail = render_reminder_email(
    level=shown_level,
    invoice=ctx.invoice,
    customer=ctx.customer,
    company=ctx.company,
    amount=ctx.amount,
    # A paid sample still shows a reminder with something to pay.
    remaining=ctx.facts.remaining if ctx.facts.remaining > 0 else ctx.amount,
    pay_by=add_days_iso(today, FINAL_REMINDER_PAY_WITHIN_DAYS),
    overdue_days=max(0, days_between_iso(ctx.invoice["due_date"], today)),
    action_url=f"{await get_base_url_for_company(company_id)}/invoice-action/exempel",
    reply_to=resolve_invoice_reply_to(ctx.company),
  )
  return {
    "invoiceId": shown_id,
    "invoiceNumber": ctx.invoice["invoice_number"],
    "level": shown_level,
    "decision": decision,
    "subject": mail.subject,
    "html": mail.html,
    "to": ctx.facts.recipient,
  }
