"""Booking review rules (accounted#130 step 2; src/lib/booking-review/rules.ts): the read every door asks first.

Stub (PLAN 4.10) for banking.delta.16's bulk-book door: loadActiveBookingReviewRules is ported, the rest of the file is
bookkeeping.api.13's.
"""

from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row

log = structlog.get_logger("booking-review/rules")


async def load_active_booking_review_rules(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """loadActiveBookingReviewRules: the company's active rules. Fails open to none, logged: every door asks here only to
  refuse early and clearly; commit_journal_entry is the line that holds whatever this read says."""
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("SELECT * FROM booking_review_rules WHERE company_id = :c AND revoked_at IS NULL ORDER BY created_at, id"), {"c": str(company_id)}
      )
      return [pg_row(row) for row in rows.mappings()]
  except DBAPIError:
    log.warning("booking review rules could not be read; the database still holds them", companyId=str(company_id))
    return []
