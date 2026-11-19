"""Shared absence (frånvaro) commands over salary_absence_days (port of src/lib/salary/absence.ts, ported early by
salary.api.01), for the dashboard route, the v1 routes and the MCP executor.

Storage is strictly per-day rows; the API accepts ranges and expands them. Upserts are one native ON CONFLICT on the
natural key (employee, date, type), so retries are idempotent and a rejected write (the 24h cap) never drops existing
rows. Every write first checks the register lock, dry runs included.

Results are `{"ok": True, "data": ...}` or `{"ok": False, "code", "details"?}` (AbsenceResult).
"""

from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message, sqlstate
from api.bookkeeping.rows import pg_row
from api.salary.register_locks import assert_register_dates_unlocked, assert_register_range_unlocked

ABSENCE_RANGE_MAX_DAYS = 92

_COLUMNS = "id, absence_date, absence_type, hours, notes, salary_run_employee_id, created_at, updated_at"


def _internal(error: DBAPIError) -> dict[str, Any]:
  return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(error)}}


async def assert_employee(session: AsyncSession, company_id: Any, employee_id: str) -> dict[str, Any]:
  """The employee of the company, or EMPLOYEE_NOT_FOUND. A malformed id is the database's refusal (INTERNAL_ERROR)."""
  result = await attempt(
    session, "SELECT id FROM employees WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": employee_id, "c": company_id}
  )
  if result.error is not None:
    return _internal(result.error)
  if not result.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  return {"ok": True, "data": {"id": str(result.rows[0]["id"])}}


def expand_date_range(from_: str, to: str, *, include_weekends: bool = False) -> list[str] | None:
  """[from, to] (inclusive, ISO dates) as per-day ISO strings, weekends skipped unless asked for. None when the range
  is inverted, unparseable or longer than ABSENCE_RANGE_MAX_DAYS."""
  try:
    start, end = date.fromisoformat(from_), date.fromisoformat(to)
  except ValueError:
    return None
  if start > end:
    return None
  span = (end - start).days + 1
  if span > ABSENCE_RANGE_MAX_DAYS:
    return None
  dates: list[str] = []
  for i in range(span):
    d = start + timedelta(days=i)
    if not include_weekends and d.weekday() >= 5:
      continue
    dates.append(d.isoformat())
  return dates


def map_insert_error(error: DBAPIError) -> dict[str, Any]:
  message = db_message(error)
  code = sqlstate(error)
  # Privilege denial (42501): a server-side configuration error, kept distinct from INTERNAL_ERROR.
  if code == "42501":
    return {"code": "DB_PERMISSION_DENIED", "details": {"message": message}}
  # The 24h cap trigger raises check_violation with 'Total tid' text.
  if "Total tid" in message:
    return {"code": "ABSENCE_HOURS_CONFLICT", "details": {"message": message}}
  if code == "23514":
    return {"code": "VALIDATION_ERROR", "details": {"message": message}}
  return {"code": "INTERNAL_ERROR", "details": {"message": message}}


async def list_absence_days(
  session: AsyncSession, *, company_id: Any, employee_id: str, from_: str, to: str, absence_type: str | None = None
) -> dict[str, Any]:
  emp = await assert_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  sql = (
    f"SELECT {_COLUMNS} FROM salary_absence_days WHERE company_id = :c AND employee_id = CAST(:e AS uuid) "
    + "AND absence_date >= CAST(CAST(:f AS text) AS date) AND absence_date <= CAST(CAST(:t AS text) AS date)"
  )
  params: dict[str, Any] = {"c": company_id, "e": employee_id, "f": from_, "t": to}
  if absence_type:
    sql += " AND absence_type = :type"
    params["type"] = absence_type
  result = await attempt(session, sql + " ORDER BY absence_date ASC", params)
  if result.error is not None:
    return _internal(result.error)
  return {"ok": True, "data": [pg_row(r) for r in result.rows]}


_UPSERT = f"""
  INSERT INTO salary_absence_days (company_id, employee_id, absence_date, absence_type, hours, notes, salary_run_employee_id)
  SELECT CAST(r->>'company_id' AS uuid), CAST(r->>'employee_id' AS uuid), CAST(r->>'absence_date' AS date), r->>'absence_type',
         CAST(r->>'hours' AS numeric), r->>'notes', CAST(r->>'salary_run_employee_id' AS uuid)
  FROM jsonb_array_elements(:rows) WITH ORDINALITY AS t(r, n) ORDER BY n
  ON CONFLICT (employee_id, absence_date, absence_type) DO UPDATE SET
    company_id = EXCLUDED.company_id, hours = EXCLUDED.hours, notes = EXCLUDED.notes,
    salary_run_employee_id = EXCLUDED.salary_run_employee_id
  RETURNING {_COLUMNS}
"""


async def _upsert(session: AsyncSession, rows: Sequence[dict[str, Any]]) -> Any:
  """supabase-js .upsert(rows, { onConflict }) as one statement: every given column is written on conflict."""
  payload = [{**r, "company_id": str(r["company_id"]), "hours": r["hours"]} for r in rows]
  stmt = text(_UPSERT).bindparams(bindparam("rows", type_=JSONB))
  return await attempt(session, stmt, {"rows": payload})


async def upsert_absence_day(session: AsyncSession, *, company_id: Any, employee_id: str, day: dict[str, Any]) -> dict[str, Any]:
  emp = await assert_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  locked = await assert_register_dates_unlocked(session, company_id, [day["absence_date"]])
  if locked:
    return locked
  result = await _upsert(
    session,
    [
      {
        "company_id": company_id,
        "employee_id": employee_id,
        "absence_date": day["absence_date"],
        "absence_type": day["absence_type"],
        "hours": day["hours"],
        "notes": day.get("notes"),
        "salary_run_employee_id": day.get("salary_run_employee_id"),
      }
    ],
  )
  if result.error is not None:
    return {"ok": False, **map_insert_error(result.error)}
  return {"ok": True, "data": pg_row(result.rows[0])}


async def upsert_absence_range(
  session: AsyncSession,
  *,
  company_id: Any,
  employee_id: str,
  from_: str,
  to: str,
  absence_type: str,
  hours_per_day: float | None = None,
  notes: str | None = None,
  include_weekends: bool = False,
  dry_run: bool = False,
) -> dict[str, Any]:
  emp = await assert_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  dates = expand_date_range(from_, to, include_weekends=include_weekends)
  if dates is None:
    return {"ok": False, "code": "ABSENCE_RANGE_TOO_LARGE", "details": {"from": from_, "to": to, "max_days": ABSENCE_RANGE_MAX_DAYS}}
  # Checked before the dry-run branch: a preview must report the lock.
  locked = await assert_register_dates_unlocked(session, company_id, dates)
  if locked:
    return locked
  hours = hours_per_day if hours_per_day is not None else 8
  rows = [
    {
      "company_id": company_id,
      "employee_id": employee_id,
      "absence_date": d,
      "absence_type": absence_type,
      "hours": hours,
      "notes": notes,
      "salary_run_employee_id": None,
    }
    for d in dates
  ]
  if dry_run:
    return {
      "ok": True,
      "data": {"count": len(rows), "days": [{"absence_date": r["absence_date"], "absence_type": r["absence_type"], "hours": r["hours"]} for r in rows]},
    }
  if not rows:
    return {"ok": True, "data": {"count": 0, "days": []}}
  result = await _upsert(session, rows)
  if result.error is not None:
    return {"ok": False, **map_insert_error(result.error)}
  inserted = [pg_row(r) for r in result.rows]
  return {"ok": True, "data": {"count": len(inserted), "days": inserted}}


async def delete_absence_range(
  session: AsyncSession, *, company_id: Any, employee_id: str, from_: str, to: str, absence_type: str | None = None, dry_run: bool = False
) -> dict[str, Any]:
  emp = await assert_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  locked = await assert_register_range_unlocked(session, company_id, from_, to)
  if locked:
    return locked
  where = (
    "company_id = :c AND employee_id = CAST(:e AS uuid) AND absence_date >= CAST(CAST(:f AS text) AS date) AND absence_date <= CAST(CAST(:t AS text) AS date)"
  )
  params: dict[str, Any] = {"c": company_id, "e": employee_id, "f": from_, "t": to}
  if absence_type:
    where += " AND absence_type = :type"
    params["type"] = absence_type
  if dry_run:
    counted = await attempt(session, f"SELECT count(*) AS n FROM salary_absence_days WHERE {where}", params)
    if counted.error is not None:
      return _internal(counted.error)
    return {"ok": True, "data": {"deleted_count": int(counted.rows[0]["n"])}}
  deleted = await attempt(session, f"DELETE FROM salary_absence_days WHERE {where} RETURNING id", params)
  if deleted.error is not None:
    return _internal(deleted.error)
  return {"ok": True, "data": {"deleted_count": len(deleted.rows)}}
