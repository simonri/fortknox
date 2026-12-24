"""Sending one reminder (src/lib/reminders/dispatch.ts, invoicing.api.27).

Stub (PLAN 4.10), needed by a reminders route (invoicing.api.15). Answers are mappings with the TypeScript's keys.
"""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

type ReminderMode = Literal["approved", "automatic", "manual"]


async def dispatch_reminder(
  session: AsyncSession,
  *,
  company_id: UUID,
  invoice_id: str,
  actor_user_id: UUID,
  mode: ReminderMode,
  bank_attested: bool = False,
  channel: Any,
  log: Any,
) -> dict[str, Any]:
  """dispatchReminder: decide the invoice again from fresh facts, check the bank, reserve the level and send. Answers {status:
  'sent' | 'skipped' | 'failed', ...}; raises ReminderInvoiceNotFoundError. The TS's statements each committed on their own:
  the port must keep the reservation when a later step fails, and leave the session usable for the caller's next invoice."""
  raise PortStub("src/lib/reminders/dispatch.ts:dispatchReminder")
