"""May this posted line's dimension tags change? Asked without writing (port of src/lib/dimensions/retag-lock.ts,
ported early by ledger.delta.01).

The retag refuses a line whose verifikat sits in a closed or locked fiscal period, or on or before the company lock
date: past a lock the tags change with a rättelseverifikat, like everything else on the line. This is the one place a
retag door asks the question before the write. The verdict itself is period_lock_verdict (api.bookkeeping.period_status),
the one every other door reads; here it is asked for many lines on two reads. The preview and the commit both call
retag_block_of, so they give the same answer for the same state. The retag stays the gate: it checks again at the
write, and a period locked in between is refused there.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal, TypedDict, get_args
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Uuid

from api.bookkeeping.period_status import PeriodLockFacts, period_lock_verdict

type RetagBlockReason = Literal["period_closed", "period_locked", "company_lock_date"]
RETAG_BLOCK_REASONS: tuple[RetagBlockReason, ...] = get_args(RetagBlockReason.__value__)


class RetagLockSubject(TypedDict):
  """What the lock check reads of the verifikat a line belongs to."""

  entry_date: str
  fiscal_period_id: str | None


@dataclass(frozen=True, slots=True)
class RetagLockFacts:
  # company_settings.bookkeeping_locked_through: everything on or before it is locked.
  lock_through: str | None
  # The fiscal periods the verifikat belong to, by id.
  periods: Mapping[str, PeriodLockFacts] = field(default_factory=dict)


class RetagBlock(TypedDict):
  reason: RetagBlockReason
  # The Swedish refusal: the sentence the retag raises for the same state.
  message: str


# Period ids per read, as the TS's `.in()` chunks.
PERIOD_ID_CHUNK = 100

_SETTINGS = text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c")
_PERIODS = text("SELECT id, is_closed, locked_at FROM fiscal_periods WHERE company_id = :c AND id = ANY(:ids)").bindparams(
  bindparam("ids", type_=ARRAY(Uuid()))
)


async def fetch_retag_lock_facts(session: AsyncSession, company_id: UUID, period_ids: Iterable[str | UUID | None]) -> RetagLockFacts:
  """The lock state of the company and of the given fiscal periods. Raises when either read fails: a period whose
  state could not be read is never shown as open."""
  async with session.begin_nested():
    raw_lock = (await session.execute(_SETTINGS, {"c": company_id})).scalar_one_or_none()
  lock_through = raw_lock.isoformat() if raw_lock is not None else None

  ids = list(dict.fromkeys(str(i) for i in period_ids if i is not None and str(i) != ""))
  periods: dict[str, PeriodLockFacts] = {}
  for start in range(0, len(ids), PERIOD_ID_CHUNK):
    chunk = [UUID(i) for i in ids[start : start + PERIOD_ID_CHUNK]]
    async with session.begin_nested():
      rows = (await session.execute(_PERIODS, {"c": company_id, "ids": chunk})).mappings().all()
    for row in rows:
      locked_at = row["locked_at"]
      periods[str(row["id"])] = {
        "id": str(row["id"]),
        "is_closed": row["is_closed"],
        "locked_at": locked_at.isoformat() if locked_at is not None else None,
      }
  return RetagLockFacts(lock_through=lock_through, periods=periods)


STORNO_HINT = "använd rättelseverifikat (storno)"


def retag_block_of(facts: RetagLockFacts, subject: RetagLockSubject) -> RetagBlock | None:
  """Why a line of this verifikat cannot be retagged, else None. The period's own state is asked before the company
  lock date, as the retag does: a closed period stays closed wherever the lock date is moved, so it is the reason to
  give. A verifikat whose period is not among the facts is judged on the lock date alone, which is also what the
  retag does with a period it cannot find."""
  period_id = subject["fiscal_period_id"]
  period = facts.periods.get(str(period_id)) if period_id else None
  own_period = period_lock_verdict(subject["entry_date"], None, period).status.status
  if own_period == "closed":
    return {"reason": "period_closed", "message": f"Perioden är stängd: {STORNO_HINT} för att ändra dimensioner."}
  if own_period == "locked":
    return {"reason": "period_locked", "message": f"Perioden är låst: {STORNO_HINT} för att ändra dimensioner."}
  if period_lock_verdict(subject["entry_date"], facts.lock_through, period).layer == "company_lock_date":
    return {"reason": "company_lock_date", "message": f"Bokföringen är låst t.o.m. {facts.lock_through}: {STORNO_HINT}."}
  return None
