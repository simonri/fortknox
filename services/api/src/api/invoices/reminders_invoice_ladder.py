"""An invoice's place on the reminder ladder (src/lib/reminders/invoice-ladder.ts, invoicing.api.28).

Stub (PLAN 4.10), needed by a reminders route (invoicing.api.15). Answers are mappings with the TypeScript's keys.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_invoice_reminder_ladder(session: AsyncSession, company_id: UUID, invoice_id: str, *, now: datetime) -> dict[str, Any]:
  """loadInvoiceReminderLadder: {on, follows, days}; raises ReminderInvoiceNotFoundError."""
  raise PortStub("src/lib/reminders/invoice-ladder.ts:loadInvoiceReminderLadder")
