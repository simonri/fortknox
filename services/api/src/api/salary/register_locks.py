"""Register locks: the calendar dates a salary run has already read (port of src/lib/salary/register-locks.ts, ported
early by salary.api.01).

A run in review, approved, paid or booked has consumed the absence and worked-days registers for its deviation
window; writing to those dates afterwards is refused with SALARY_REGISTER_DATES_LOCKED_BY_RUN. Draft runs and
corrected originals never lock. Dry runs go through the same check.
"""

from collections.abc import Callable, Sequence
from datetime import date, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.rows import pg_row
from api.salary.deviation_period import DateWindow, run_deviation_window

REGISTER_LOCKING_RUN_STATUSES = ("review", "approved", "paid", "booked")
SALARY_REGISTER_DATES_LOCKED_BY_RUN = "SALARY_REGISTER_DATES_LOCKED_BY_RUN"


def _dates_between(start: str, end: str) -> list[str]:
  """Every ISO date in [start, end], inclusive."""
  try:
    s, e = date.fromisoformat(start), date.fromisoformat(end)
  except ValueError:
    return []
  if s > e:
    return []
  return [(s + timedelta(days=i)).isoformat() for i in range((e - s).days + 1)]


async def _find_lock(session: AsyncSession, company_id: Any, pick: Callable[[DateWindow], list[str]]) -> dict[str, Any]:
  """`{"ok": True, "lock": <lock> | None}` or `{"ok": False, "code": "INTERNAL_ERROR", "details": {"message"}}`: the
  earliest locking run whose window holds a picked date."""
  result = await attempt(
    session,
    "SELECT id, status, period_year, period_month, deviation_period_start, deviation_period_end FROM salary_runs "
    + "WHERE company_id = :c AND status IN ('review', 'approved', 'paid', 'booked')",
    {"c": company_id},
  )
  if result.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(result.error)}}
  runs = [pg_row(r) for r in result.rows]
  runs = [r for r in runs if r["status"] in REGISTER_LOCKING_RUN_STATUSES]
  runs.sort(key=lambda r: (r["period_year"], r["period_month"]))
  for run in runs:
    window = run_deviation_window(run)
    locked = sorted(set(pick(window)))
    if not locked:
      continue
    return {
      "ok": True,
      "lock": {
        "salary_run_id": run["id"],
        "status": run["status"],
        "period_year": run["period_year"],
        "period_month": run["period_month"],
        "deviation_period_start": window.start,
        "deviation_period_end": window.end,
        "locked_dates": locked,
      },
    }
  return {"ok": True, "lock": None}


async def find_run_locking_dates(session: AsyncSession, company_id: Any, dates: Sequence[str]) -> dict[str, Any]:
  """The run (if any) whose window contains one or more of `dates`. An empty list never queries."""
  if not dates:
    return {"ok": True, "lock": None}
  return await _find_lock(session, company_id, lambda w: [d for d in dates if w.start <= d <= w.end])


async def find_run_locking_range(session: AsyncSession, company_id: Any, from_: str, to: str) -> dict[str, Any]:
  """The run (if any) whose window overlaps [from, to]; locked_dates is the overlap, per day."""
  return await _find_lock(session, company_id, lambda w: _dates_between(max(from_, w.start), min(to, w.end)))


def _to_failure(result: dict[str, Any]) -> dict[str, Any] | None:
  if not result["ok"]:
    return result
  if result["lock"] is None:
    return None
  return {"ok": False, "code": SALARY_REGISTER_DATES_LOCKED_BY_RUN, "details": result["lock"]}


async def assert_register_dates_unlocked(session: AsyncSession, company_id: Any, dates: Sequence[str]) -> dict[str, Any] | None:
  """The failure to hand back for a write targeting explicit dates, or None when it may proceed."""
  return _to_failure(await find_run_locking_dates(session, company_id, dates))


async def assert_register_range_unlocked(session: AsyncSession, company_id: Any, from_: str, to: str) -> dict[str, Any] | None:
  """The failure to hand back for a write targeting a date range, or None when it may proceed."""
  return _to_failure(await find_run_locking_range(session, company_id, from_, to))
