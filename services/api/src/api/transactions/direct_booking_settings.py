"""The company's one-click switch (port of src/lib/transactions/direct-booking-settings.ts; banking.api.18, its body
ported ahead by bookkeeping.delta.05 for the /rules routes, stubs/bookkeeping.csv).

company_settings.direct_booking_enabled, as every surface that applies the direct-booking policy reads it. A company
without a settings row has the column's default: on. Any failed read answers off, so a failed read makes a booking ask
once more than it had to, never once less. (The TS also answered on for a database the column's migration had not
reached, 42703; Fortknox's schema has the column, so that branch has nothing to do.)
"""

from typing import Any, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger("transactions/direct-booking-settings")


class DirectBookingSettings(TypedDict):
  enabled: bool


async def read_direct_booking_settings(session: AsyncSession, company_id: Any) -> DirectBookingSettings:
  """readDirectBookingSettings. The read runs in a savepoint, so a failed one leaves the caller's transaction usable."""
  try:
    async with session.begin_nested():
      value = (await session.execute(text("SELECT direct_booking_enabled FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one_or_none()
  except Exception as error:
    log.warning("direct booking setting unreadable; every suggestion asks for a review", companyId=str(company_id), error=str(error))
    return {"enabled": False}
  return {"enabled": value is not False}
