"""A staged operation whose booking date a period lock covers (port of src/lib/pending-operations/period-lock.ts).

Approving a proposal that posts a verifikat on a locked date is refused by the lock triggers, and the refusal closes the
proposal. The stager is told when it stages, and the person sees it in the approval queue before the click. The verdict is
read when it is asked for, never stored on the row: the lock may come or go while the proposal waits.

Only the operation types in `_POSTING_DATE` are judged: those whose approval posts a verifikat on a date the staged row
states. A date on any other row is no posting date, and telling its approver "locked" would block an approval that works.
Adding a type means reading its executor to the posting.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_status import PeriodLockForDate, resolve_period_locks_for_dates
from api.common.invariants.iso_date import is_sane_date_string

log = structlog.get_logger("pending-operations/period-lock")

# Where each judged operation type states the date its approval posts on.
_POSTING_DATE: Mapping[str, Callable[[Mapping[str, Any]], Any]] = {
  # commitCreateVoucher posts the verifikat on params.entry_date.
  "create_voucher": lambda op: (op.get("params") or {}).get("entry_date"),
  # categorizeMatchedTransaction books the bank row on the row's own date, which every stager states as preview.date.
  "categorize_transaction": lambda op: (op.get("preview_data") or {}).get("date"),
}


class StagedPeriodLock(TypedDict):
  """The lock that stops an approval, as the approval queue reads it from preview_data.period_status of a listed row."""

  period_id: str | None
  status: Literal["locked", "closed"]
  # The company lock date the posting date is on or before ("låst t.o.m."). None when the fiscal year's own lock or its
  # closing stops the posting.
  lock_date: str | None
  # The date the approval would post on.
  date: str


def staged_posting_date(op: Mapping[str, Any]) -> str | None:
  """The date approving the operation posts a verifikat on, or None for a type that is not judged or a row without one. A date
  that does not exist is none: it would fail the period read for every row listed with it."""
  read = _POSTING_DATE.get(op["operation_type"])
  date = read(op) if read else None
  return date if isinstance(date, str) and is_sane_date_string(date) else None


def staged_period_lock(date: str, lock: PeriodLockForDate | None) -> StagedPeriodLock | None:
  """The lock on `date` as a stop, or None when the date is open. A lock that could not be read is no stop here: the triggers
  decide at approval."""
  if lock is None or lock.status.lookup_failed or lock.status.status == "open":
    return None
  return {
    "period_id": lock.status.period_id,
    "status": lock.status.status,
    "lock_date": lock.status.lock_date if lock.layer == "company_lock_date" else None,
    "date": date,
  }


def staged_period_lock_note(op: Mapping[str, Any], checked_date: str | None, lock: PeriodLockForDate | None) -> str | None:
  """What the staging answer tells the stager when the operation's posting date is locked now: that the proposal cannot be
  approved as it stands, and the two ways on. None when the type is not judged, `checked_date` is not its posting date, or the
  date is open."""
  date = staged_posting_date(op)
  if not date or date != checked_date:
    return None
  stop = staged_period_lock(date, lock)
  if stop is None:
    return None
  if stop["status"] == "closed":
    return (
      f"PERIOD CLOSED: {date} is in a fiscal year closed with a year-end closing, so this proposal cannot be approved as it stands: "
      + "the approval is refused and nothing is booked. A closed year is not unlocked. Tell the user, and stage the entry again with a date in the "
      + "open fiscal year."
    )
  what = f"is on or before the company lock date (bookkeeping is locked through {stop['lock_date']})" if stop["lock_date"] else "is in a locked fiscal year"
  unlock = (
    "the user moves the lock date back first (gnubok_update_bookkeeping_lock, or Inställningar > Bokföring in the app)"
    if stop["lock_date"]
    else "the user unlocks the year first (gnubok_unlock_period, or Inställningar > Räkenskapsår in the app)"
  )
  return (
    f"PERIOD LOCKED: {date} {what}, so this proposal cannot be approved as it stands: the approval is refused with PERIOD_LOCKED and nothing "
    + "is booked. Tell the user, then either stage it again with a date in an open period (and reject this one), or "
    + f"{unlock} and it is approved after that."
  )


async def with_period_locks(session: AsyncSession, company_id: UUID, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
  """The listed rows, each judged operation whose posting date is locked now carrying the lock as
  preview_data.period_status. Nothing is read when no row is judged. A failed read lists the rows as stored: the queue then
  says nothing about locks and the triggers decide."""
  dates = [staged_posting_date(row) for row in rows]
  wanted = [date for date in dates if date is not None]
  if not wanted:
    return list(rows)
  try:
    locks = await resolve_period_locks_for_dates(session, company_id, wanted)
  except Exception as err:
    log.warning("period locks could not be read for the approval queue", companyId=str(company_id), error=str(err))
    return list(rows)

  def listed(row: dict[str, Any], date: str | None) -> dict[str, Any]:
    stop = staged_period_lock(date, locks.get(date)) if date else None
    return {**row, "preview_data": {**(row.get("preview_data") or {}), "period_status": stop}} if stop else row

  return [listed(row, date) for row, date in zip(rows, dates, strict=True)]
