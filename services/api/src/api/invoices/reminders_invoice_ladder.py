"""Whether the daily ladder reminds one invoice by itself (src/lib/reminders/invoice-ladder.ts), for the invoice page's
Påminnelser card: the schedule ("efter 15, 30 och 45 dagar") is promised only where it holds, never on an invoice dated before
reminders were turned on, an imported or registered one, or one the policy stops for any other reason."""

from collections.abc import Sequence
from datetime import datetime
from typing import TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, today_iso_stockholm
from api.invoices.reminders_enabled import reminders_active_for
from api.invoices.reminders_facts import load_reminder_context
from api.invoices.reminders_policy import ReminderHistoryEntry, ReminderInvoiceFacts, ReminderSchedule, decide_reminder, reminder_schedule


class InvoiceReminderLadder(TypedDict):
  # The company's reminders are on (and the product switch is).
  on: bool
  # The ladder reminds this invoice by itself.
  follows: bool
  # Days after the due date for level 1, 2 and 3.
  days: list[int]


def ladder_follows(
  *, today: str, schedule: ReminderSchedule, enabled_at: str | None, invoice: ReminderInvoiceFacts, history: Sequence[ReminderHistoryEntry]
) -> bool:
  """Asked of the policy itself, not of a copy of its rules: the invoice is decided as the daily run would decide it on the day
  its first reminder falls due, or today when that day has passed. A reminder then, or a later level that waits for its day,
  means the ladder follows it; any skip means it does not."""
  first_due = add_days_iso(invoice.due_date, schedule[0])
  decision = decide_reminder(today=max(today, first_due), schedule=schedule, enabled_at=enabled_at, invoice=invoice, history=history)
  return decision["kind"] == "remind" or decision["reason"] == "not_due"


async def load_invoice_reminder_ladder(
  session: AsyncSession, company_id: UUID, invoice_id: UUID | str, *, now: datetime, sending_enabled: bool | None = None
) -> InvoiceReminderLadder:
  """The invoice's place on the ladder, from the same facts the send reads. Raises ReminderInvoiceNotFoundError."""
  ctx = await load_reminder_context(session, company_id, invoice_id)
  schedule = reminder_schedule(ctx.company)
  on = reminders_active_for(ctx.company["send_invoice_reminders"], sending_enabled)
  follows = (
    on
    and not ctx.company_inactive
    and ladder_follows(
      today=today_iso_stockholm(now), schedule=schedule, enabled_at=ctx.company["reminders_enabled_at"], invoice=ctx.facts, history=ctx.history
    )
  )
  return {"on": on, "follows": follows, "days": list(schedule)}
