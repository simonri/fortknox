"""The period verdict for one date, read the way the DB triggers enforce it (src/lib/core/bookkeeping/period-status.ts,
bookkeeping.api.17). Stub: added by ledger.delta.01 for lib/dimensions/retag-lock.ts; bookkeeping ports the body."""

from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

from api.bookkeeping.period_service import PeriodStatusForDate
from api.common.port_stub import PortStub

type PeriodLockLayer = Literal["company_lock_date", "fiscal_period"]


class PeriodLockFacts(TypedDict):
  """What the verdict reads of a fiscal period (the period covering a date)."""

  id: str
  is_closed: NotRequired[bool | None]
  locked_at: NotRequired[str | None]


@dataclass(frozen=True, slots=True)
class PeriodLockForDate:
  """The verdict of resolvePeriodStatusForDate with the layer that decided it (None when open or the lookup failed)."""

  status: PeriodStatusForDate
  layer: PeriodLockLayer | None


def period_lock_verdict(date: str, lock_through: str | None, period: PeriodLockFacts | None) -> PeriodLockForDate:
  raise PortStub("src/lib/core/bookkeeping/period-status.ts:periodLockVerdict")


class BookableFiscalPeriod(TypedDict):
  period_start: str
  period_end: str
  is_closed: bool | None
  locked_at: str | None


@dataclass(frozen=True, slots=True)
class BookableDate:
  date: str
  reason: Literal["company_lock_date", "period_closed", "period_locked"] | None


def first_bookable_date(date: str, locked_through: str | None, fiscal_periods: list[BookableFiscalPeriod]) -> BookableDate:
  """firstBookableDate (ported early by bookkeeping.delta.20 for storno_target): the first date on or after `date`
  that neither the company lock date nor a closed or locked period covers, and why it moved."""
  from api.common.dates import add_days_iso

  first = date
  reason: Literal["company_lock_date", "period_closed", "period_locked"] | None = None
  if locked_through and first <= locked_through:
    first = add_days_iso(locked_through, 1)
    reason = "company_lock_date"
  for fp in sorted(fiscal_periods, key=lambda p: p["period_start"]):
    if fp["period_start"] > first or fp["period_end"] < first:
      continue
    if not fp["is_closed"] and not fp["locked_at"]:
      break
    reason = reason or ("period_closed" if fp["is_closed"] else "period_locked")
    first = add_days_iso(fp["period_end"], 1)
  return BookableDate(first, reason)
