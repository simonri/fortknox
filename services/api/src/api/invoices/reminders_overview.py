"""What the turn-on sheet and the invoice list's offer show (src/lib/reminders/overview.ts, invoicing.api.28).

Stub (PLAN 4.10), needed by a reminders route (invoicing.api.15). Answers are mappings with the TypeScript's keys.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_reminder_summary(session: AsyncSession, company_id: UUID, *, now: datetime) -> dict[str, Any]:
  """loadReminderSummary: {available, enabled, enabledAt, collectionsConnected, offerableCount}."""
  raise PortStub("src/lib/reminders/overview.ts:loadReminderSummary")


async def load_reminder_overview(session: AsyncSession, company_id: UUID, *, now: datetime) -> dict[str, Any]:
  """loadReminderOverview: the summary with {schedule, overdueCount, pickable, pickableTruncated, automatic}."""
  raise PortStub("src/lib/reminders/overview.ts:loadReminderOverview")
