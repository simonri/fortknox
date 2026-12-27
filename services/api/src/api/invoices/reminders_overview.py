"""What the turn-on sheet shows (src/lib/reminders/overview.ts, accounted#104): whether reminders can be turned on here, whether
they are, the days of the ladder, and the overdue invoices a person may remind once, now.

Turning reminders on only enrols invoices issued from then on (reminders_policy), so the overdue invoices of today get nothing
by themselves. The sheet offers the ones issued and delivered from Fortknox, each left unticked: the person picks. Imported
invoices are never offered in bulk (the old sender reminded imported history that was long paid); they are reminded one by one
from the invoice."""

from datetime import datetime
from decimal import Decimal
from typing import TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import days_between_iso, today_iso_stockholm
from api.invoices.collections_rows import Row, read_row, read_rows
from api.invoices.overdue import OVERDUE_INVOICE_SQL
from api.invoices.reminders_automatic import AutomaticReminderState, load_automatic_reminder_state
from api.invoices.reminders_enabled import reminders_active_for, reminders_sending_enabled
from api.invoices.reminders_facts import load_reminder_context
from api.invoices.reminders_policy import ReminderSchedule, decide_reminder, reminder_schedule
from api.money import round_ore

PICKABLE_SCAN_LIMIT = 100
"""Overdue invoices read for the pick list, newest due date first."""

TURN_ON_OFFER_NOTICE_ID = "reminders_turn_on_offer"
"""The id the invoice list's offer is dismissed under (the web's lib/reminders/turn-on.ts)."""


class PickableInvoice(TypedDict):
  invoice_id: str
  invoice_number: str | None
  customer_name: str | None
  recipient: str
  due_date: str
  overdue_days: int | float
  remaining_amount: Decimal
  currency: str


class ReminderSummary(TypedDict):
  """What the invoice list needs to choose between the offer, the status control and nothing: flags and one count, a handful of
  queries, never the pick list."""

  # The product switch (REMINDERS_SENDING_ENABLED): without it nothing can be turned on.
  available: bool
  # The company's reminders are on (and the product switch is).
  enabled: bool
  enabledAt: str | None
  # A collections provider reminds this company's customers; our reminders stay off.
  collectionsConnected: bool
  # Overdue invoices the sheet could offer to pick: in the summary one count, in the full overview the pick list's length.
  offerableCount: int


class ReminderScheduleDays(TypedDict):
  days: list[int]


class ReminderOverview(ReminderSummary):
  schedule: ReminderScheduleDays
  # Issued invoices still owed past their due date.
  overdueCount: int
  # Overdue invoices issued and delivered from Fortknox before reminders were on: remindable once, now.
  pickable: list[PickableInvoice]
  # More overdue invoices than PICKABLE_SCAN_LIMIT were there to look at.
  pickableTruncated: bool
  # Automatic sending: on, and whether it may be offered.
  automatic: AutomaticReminderState


async def _count_offerable_invoices(session: AsyncSession, company_id: UUID, today: str) -> int:
  """The overdue invoices the sheet could offer, as far as one count can tell them apart: an owed customer invoice of our own
  (not a credit note, not self-billed, not on autogiro) past its due date, whose customer has an email address and is not marked
  "Skicka aldrig påminnelser", with an email send from Fortknox on record (sent or marked sent). What only the full decision sees
  stays out of it: a bounced send, a delivery by Peppol alone, a credit note against the invoice, an address the send would
  refuse, history from another system. So a migrated company, whose invoices have no send of ours, is not offered its imported
  backlog."""
  count = await session.execute(
    text(f"""
      SELECT count(*) FROM invoices
      WHERE company_id = :c AND {OVERDUE_INVOICE_SQL} AND is_self_billed = false AND autogiro_payer_number IS NULL
        AND EXISTS (SELECT 1 FROM customers cu WHERE cu.id = invoices.customer_id AND cu.email <> '' AND cu.reminders_excluded = false)
        AND EXISTS (SELECT 1 FROM invoice_deliveries d WHERE d.invoice_id = invoices.id AND d.status IN ('sent', 'marked_sent'))
    """),
    {"c": company_id, "today": today},
  )
  return int(count.scalar_one())


async def _load_switches(session: AsyncSession, company_id: UUID) -> tuple[Row, bool]:
  settings = await read_row(
    session,
    """SELECT send_invoice_reminders, reminders_enabled_at, reminder_days_level_1, reminder_days_level_2, reminder_days_level_3
       FROM company_settings WHERE company_id = :c""",
    c=company_id,
  )
  # The provider reminds a connected company's customers (collections_reminder_guard).
  connection = await read_row(session, "SELECT id FROM collection_connections WHERE company_id = :c AND state = 'active' LIMIT 1", c=company_id)
  return settings or {}, connection is not None


async def load_reminder_summary(session: AsyncSession, company_id: UUID, *, now: datetime, sending_enabled: bool | None = None) -> ReminderSummary:
  """The invoice list's read: the switches and the offer's count, without the pick list (each of its invoices reads a dozen
  tables). The count is asked only where the offer can show: reminders off, no collections provider."""
  available = reminders_sending_enabled() if sending_enabled is None else sending_enabled
  settings, connected = await _load_switches(session, company_id)
  enabled = reminders_active_for(settings.get("send_invoice_reminders"), available)
  offerable = available and not enabled and not connected
  return {
    "available": available,
    "enabled": enabled,
    "enabledAt": settings.get("reminders_enabled_at"),
    "collectionsConnected": connected,
    "offerableCount": await _count_offerable_invoices(session, company_id, today_iso_stockholm(now)) if offerable else 0,
  }


async def _pick(
  session: AsyncSession, company_id: UUID, invoice_id: str, *, today: str, schedule: ReminderSchedule, enabled_at: str | None
) -> PickableInvoice | None:
  ctx = await load_reminder_context(session, company_id, invoice_id)
  if ctx.company_inactive or not ctx.facts.recipient:
    return None
  # Decided as the ladder would: what it leaves out only for being older than the turn-on is what a person may pick.
  decision = decide_reminder(today=today, schedule=schedule, enabled_at=enabled_at, invoice=ctx.facts, history=ctx.history)
  if decision["kind"] != "skip" or decision["reason"] != "before_enabled":
    return None
  return {
    "invoice_id": ctx.invoice["id"],
    "invoice_number": ctx.invoice["invoice_number"],
    "customer_name": ctx.customer["name"] if ctx.customer else None,
    "recipient": ctx.facts.recipient,
    "due_date": ctx.invoice["due_date"],
    "overdue_days": days_between_iso(ctx.invoice["due_date"], today),
    "remaining_amount": round_ore(ctx.facts.remaining),
    "currency": ctx.invoice["currency"],
  }


async def load_reminder_overview(session: AsyncSession, company_id: UUID, *, now: datetime, sending_enabled: bool | None = None) -> ReminderOverview:
  """loadReminderOverview: the whole sheet."""
  available = reminders_sending_enabled() if sending_enabled is None else sending_enabled
  today = today_iso_stockholm(now)
  settings, connected = await _load_switches(session, company_id)
  # The one overdue rule (api.invoices.overdue), so a sent credit note or a proforma is never counted or offered here.
  overdue = await read_rows(
    session,
    f"""SELECT id, count(*) OVER () AS overdue_count FROM invoices WHERE company_id = :c AND {OVERDUE_INVOICE_SQL}
        ORDER BY due_date DESC, id LIMIT :limit""",
    c=company_id,
    today=today,
    limit=PICKABLE_SCAN_LIMIT,
  )
  overdue_count = overdue[0]["overdue_count"] if overdue else 0
  schedule = reminder_schedule(settings)
  enabled = reminders_active_for(settings.get("send_invoice_reminders"), available)
  enabled_at = settings.get("reminders_enabled_at")

  pickable: list[PickableInvoice] = []
  offered = available and not connected
  if offered:
    # The ladder's own start while reminders are on, so what it already follows is never offered (a pick would send its level 1
    # early); while off, as if reminders started now.
    starts_at = enabled_at if enabled else now.isoformat()
    picks = [await _pick(session, company_id, row["id"], today=today, schedule=schedule, enabled_at=starts_at) for row in overdue]
    pickable = sorted((p for p in picks if p is not None), key=lambda p: -p["overdue_days"])
  return {
    "available": available,
    "enabled": enabled,
    "enabledAt": enabled_at,
    "schedule": {"days": list(schedule)},
    "collectionsConnected": connected,
    "overdueCount": overdue_count,
    "automatic": await load_automatic_reminder_state(session, company_id),
    "pickable": pickable,
    "pickableTruncated": offered and overdue_count > len(overdue),
    "offerableCount": len(pickable),
  }


async def turn_on_offer_dismissed(session: AsyncSession, company_id: UUID, user_id: UUID) -> bool:
  """Whether this user dismissed the invoice list's offer for this company (InvoiceListReminders.tsx's offerDismissed). A
  dismissal is the user's own: a colleague still sees the offer."""
  row = await read_row(
    session,
    "SELECT notice_id FROM notice_dismissals WHERE company_id = :c AND user_id = :u AND notice_id = :notice",
    c=company_id,
    u=user_id,
    notice=TURN_ON_OFFER_NOTICE_ID,
  )
  return row is not None
