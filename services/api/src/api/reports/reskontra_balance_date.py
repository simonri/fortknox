"""The day a reconciliation reads the reskontra as of (port of src/lib/reports/reskontra-balance-date.ts)."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import has_ended, today_iso_stockholm


async def reskontra_balance_date(session: AsyncSession, company_id: UUID | str, period_id: UUID | str) -> str | None:
  """reskontraBalanceDate: the fiscal year's last day, the day the account's UB belongs to. None while the year runs, or
  for a period that is not there: both read the live register."""
  period_end = (
    await session.execute(
      text("SELECT period_end FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)"),
      {"p": str(period_id), "c": str(company_id)},
    )
  ).scalar_one_or_none()
  if period_end is None:
    return None
  return period_end.isoformat() if has_ended(period_end.isoformat(), today_iso_stockholm()) else None
