"""The company's one-click switch, company_settings.direct_booking_enabled, as every surface that applies the
direct-booking policy reads it (port of src/lib/transactions/direct-booking-settings.ts, ported early by
banking.delta.03)."""

from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code
from api.transactions.direct_booking import DIRECT_BOOKING_ON, DirectBookingSettings

log = structlog.get_logger("transactions/direct-booking-settings")

_UNDEFINED_COLUMN = "42703"


async def read_direct_booking_settings(session: AsyncSession, company_id: Any) -> DirectBookingSettings:
  """A company without a settings row, and a database the migration has not reached yet, has the column's default: on.
  Any other failure answers off, so a failed read makes a booking ask once more than it had to, never once less."""
  try:
    async with session.begin_nested():
      enabled = (await session.execute(text("SELECT direct_booking_enabled FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar()
  except DBAPIError as err:
    if pg_error_code(err) == _UNDEFINED_COLUMN:
      return {**DIRECT_BOOKING_ON}
    log.warning("direct booking setting unreadable; every suggestion asks for a review", companyId=str(company_id), error=str(err.orig))
    return {"enabled": False}
  return {"enabled": enabled is not False}
