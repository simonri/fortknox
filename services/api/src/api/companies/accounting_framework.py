"""The K2/K3 framework a räkenskapsår is prepared under (BFNAR 2012:4): the fiscal-year listing and the "year running
today" rule of src/lib/company/accounting-framework.ts, ported early by tenancy.delta.01 for the framework change.
The per-year readers of the same file (resolveAccountingFramework and its kin) come with tenancy.api.05.
"""

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class FiscalYearRef:
  id: UUID
  name: str
  period_start: str
  period_end: str
  is_closed: bool
  locked_at: str | None


def pick_current_fiscal_year(years: list[FiscalYearRef], today_iso: str) -> FiscalYearRef | None:
  """The year a framework change made without naming one applies to: the year running on `today_iso`, else the
  latest year that has started, else the earliest one. None when the company has no fiscal years."""
  if not years:
    return None
  ordered = sorted(years, key=lambda y: y.period_start)
  running = next((y for y in ordered if y.period_start <= today_iso <= y.period_end), None)
  if running is not None:
    return running
  started = [y for y in ordered if y.period_start <= today_iso]
  return started[-1] if started else ordered[0]


def _iso(value: date | str) -> str:
  return value.isoformat() if isinstance(value, date) else value


async def list_fiscal_years(session: AsyncSession, company_id: UUID) -> list[FiscalYearRef]:
  """The company's fiscal years, oldest first."""
  rows = (
    await session.execute(
      text("SELECT id, name, period_start, period_end, is_closed, locked_at FROM fiscal_periods WHERE company_id = :c ORDER BY period_start ASC"),
      {"c": company_id},
    )
  ).all()
  return [
    FiscalYearRef(
      id=r.id,
      name=r.name,
      period_start=_iso(r.period_start),
      period_end=_iso(r.period_end),
      is_closed=bool(r.is_closed),
      locked_at=r.locked_at.isoformat() if r.locked_at else None,
    )
    for r in rows
  ]
