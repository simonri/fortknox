"""How the books stand on the last day of a filed momsperiod, and the offer that follows from it: lock the books through
that day (src/lib/vat/filed-period-lock.ts).

Filing freezes nothing (filed_period_changes.py): what protects a filed period is the company lock date,
company_settings.bookkeeping_locked_through, which the database enforces on every door. It is offered where a declaration is
filed or reported as filed: in the period's filed line on the Moms page and in the answer of the MCP tools that record or
report a filing.

Whether a day is shut for writes is the ledger's verdict (period_lock_verdict, the two layers the triggers read), never
judged here. The offer is made only while the period's last day is open: a lock date at or past it covers the whole period,
and a closed or locked räkenskapsår holds the day by its own flag. The offered date is always that last day, so taking the
offer can only move the lock date forward.

The lock date holds every earlier day too, so it also stops the bokslut of a räkenskapsår that ends on or before it and is
not closed yet (a company that files January before last year's books are closed). The offer says so before it is taken:
open_year_end is that year's last day.
"""

from collections.abc import Sequence
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_status import PeriodLockFacts, period_lock_verdict
from api.bookkeeping.rows import pg_row, pg_value
from api.vat.filing_settings_repository import VatLockFactsRepository


class LockedPeriod(TypedDict):
  """The company lock date covers the period: nothing in it can change."""

  state: Literal["locked"]
  through: str


class ShutYear(TypedDict):
  """The räkenskapsår holding the period's last day is closed or locked."""

  state: Literal["year_shut"]


class OpenPeriod(TypedDict):
  """The period's last day is open for writes: the lock can be offered. `open_year_end` is the last day of the newest
  räkenskapsår the lock would hold although it is not closed yet, or None when there is none."""

  state: Literal["open"]
  lock_through: str
  open_year_end: str | None


type FiledPeriodLock = LockedPeriod | ShutYear | OpenPeriod


class FiscalYearLockFacts(PeriodLockFacts):
  """A fiscal year as the verdict reads it, with the dates that place it."""

  period_start: str
  period_end: str


def filed_period_lock(period_end: str, locked_through: str | None, fiscal_years: Sequence[FiscalYearLockFacts]) -> FiledPeriodLock:
  """filedPeriodLock, on facts the caller holds."""
  year = next((fy for fy in fiscal_years if fy["period_start"] <= period_end <= fy["period_end"]), None)
  verdict = period_lock_verdict(period_end, locked_through, year)
  if verdict.layer == "company_lock_date" and verdict.status.lock_date:
    return {"state": "locked", "through": verdict.status.lock_date}
  if verdict.layer == "fiscal_period":
    return {"state": "year_shut"}
  # An unclosed year whose last day a lock date of period_end would hold.
  held_open_years = [
    fy["period_end"] for fy in fiscal_years if not fy.get("is_closed") and period_lock_verdict(fy["period_end"], period_end, None).layer == "company_lock_date"
  ]
  return {"state": "open", "lock_through": period_end, "open_year_end": max(held_open_years, default=None)}


def _year(row: RowMapping) -> FiscalYearLockFacts:
  year = pg_row(row)
  return {
    "id": year["id"],
    "period_start": year["period_start"],
    "period_end": year["period_end"],
    "is_closed": year["is_closed"],
    "locked_at": year["locked_at"],
  }


async def read_filed_period_lock(session: AsyncSession, company_id: UUID | str, period_end: str) -> FiledPeriodLock | None:
  """readFiledPeriodLock: filed_period_lock for a door that holds neither the settings nor the fiscal years (the MCP tools).
  A lock that could not be read is never reported as open: the answer is then None, and the door offers nothing."""
  repository = VatLockFactsRepository(session, company_id)
  try:
    async with session.begin_nested():
      locked_through = pg_value(await repository.locked_through())
      years = [_year(row) for row in await repository.list_fiscal_years()]
  except Exception:  # whatever the read failed with
    return None
  return filed_period_lock(period_end, locked_through, years)
