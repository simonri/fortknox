"""Whether a company's reminders send themselves (src/lib/reminders/automatic.ts, invoicing.api.27).

Stub (PLAN 4.10), needed by a reminders route (invoicing.api.15). Answers are mappings with the TypeScript's keys.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_automatic_reminder_state(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """loadAutomaticReminderState: {on, since, eligible, cleanStreak}."""
  raise PortStub("src/lib/reminders/automatic.ts:loadAutomaticReminderState")


async def set_automatic_reminders(session: AsyncSession, *, company_id: UUID, enabled: bool, user_id: UUID, now: datetime) -> dict[str, Any]:
  """setAutomaticReminders: {ok: True, state} or {ok: False, code: 'REMINDERS_OFF' | 'REMINDERS_AUTOMATIC_NOT_YET'}. The column
  is the service role's to write (migration 20261027120300)."""
  raise PortStub("src/lib/reminders/automatic.ts:setAutomaticReminders")
