"""Turning reminders off withdraws the company's pending daily batch at once (src/lib/reminders/withdraw.ts, accounted#104): it can
no longer be approved (reminder_batch_approval_refusal answers REMINDERS_OFF), so it should not wait in Att göra until the next
reminder cron. The row is the one the cron writes for a company that has turned reminders off (reminders_gather): rejected by the
system, superseded, reason reminders_off. The cron's sweep stays behind it for a withdrawal that fails here."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import update_rows
from api.invoices.reminders_batch import REMINDER_BATCH_TYPE
from api.models.agent import PendingOperation


def withdrawn_batch(now: datetime, reason: str) -> dict[str, Any]:
  """What a batch withdrawn by the system is set to."""
  return {
    "status": "rejected",
    "resolved_at": now,
    "rejection_category": "superseded",
    "result_data": {"auto_rejected": True, "reason": reason},
  }


async def withdraw_pending_reminder_batches(session: AsyncSession, company_id: UUID, now: datetime) -> int:
  """withdrawPendingReminderBatches: withdraws the company's pending reminder batch (at most one); returns how many went. Only while
  it is still pending: an approval underway is never overwritten."""
  withdrawn = await update_rows(
    session,
    PendingOperation,
    withdrawn_batch(now, "reminders_off"),
    PendingOperation.company_id == company_id,
    PendingOperation.operation_type == REMINDER_BATCH_TYPE,
    PendingOperation.status == "pending",
  )
  return len(withdrawn)
