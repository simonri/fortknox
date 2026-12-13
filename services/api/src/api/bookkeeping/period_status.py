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
