"""The collections bank check for a reminder (src/lib/reminders/bank.ts): has the account the customer pays to synced within 24
hours, and does it show an unbooked payment that could be this invoice's (OCR, invoice number, customer and amount)? The
daily batch asks it when gathering and the send asks it again."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_bank_check import run_bank_check
from api.invoices.reminders_facts import ReminderContext


async def check_reminder_bank(session: AsyncSession, ctx: ReminderContext, *, company_id: UUID | str, today: str, now: datetime) -> dict[str, Any]:
  """run_bank_check's answer: {outcome, freshness, checkedAt, payeeAccounts, candidates, lastSyncedAt}."""
  return await run_bank_check(
    session,
    company_id,
    invoice=ctx.invoice,
    customer_name=ctx.customer["name"] if ctx.customer else None,
    remaining=ctx.facts.remaining,
    dismissed_transaction_ids=(),
    today=today,
    now=now,
  )
