"""The reminder mail as the customer would get it (src/lib/reminders/preview.ts, invoicing.api.28).

Stub (PLAN 4.10), needed by a reminders route (invoicing.api.15). Answers are mappings with the TypeScript's keys.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


class NoInvoiceToPreviewError(Exception):
  """The company has no invoice to show the reminder with."""

  def __init__(self) -> None:
    super().__init__("No invoice to preview a reminder with")


async def render_reminder_preview(
  session: AsyncSession, company_id: UUID, *, invoice_id: str | None = None, level: int | None = None, now: datetime
) -> dict[str, Any]:
  """renderReminderPreview: {invoiceId, invoiceNumber, level, decision, subject, html, to}; raises NoInvoiceToPreviewError or
  ReminderInvoiceNotFoundError."""
  raise PortStub("src/lib/reminders/preview.ts:renderReminderPreview")
