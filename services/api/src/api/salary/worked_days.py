"""Shared worked-days (arbetade timmar) commands over salary_worked_days (port of src/lib/salary/worked-days.ts, the
commands ported early by salary.api.01, the v1 request schemas ApiWorkedDays*Schema by salary.api.10).

One row per (employee, work_date). Every write first checks the register lock, dry runs included. Results are
`{"ok": True, "data": ...}` or `{"ok": False, "code", "details"?}`.
"""

from datetime import date
from typing import Annotated, Any

from pydantic import Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import OMIT, RefineCtx, ZNumber, ZodModel, ZString, gt, lte, max_len, min_len, regex, zod_refine
from api.salary.register_locks import assert_register_dates_unlocked, assert_register_range_unlocked
from api.salary.rows import attempt, db_message, insert_returning, json_rows, sqlstate, upsert_many_returning

WORKED_DAYS_RANGE_MAX_DAYS = 92

_COLUMNS = "id, work_date, hours, start_time, end_time, notes, salary_run_employee_id, created_at, updated_at"


def worked_days_range_span(from_: str, to: str) -> int | None:
  """Inclusive day count of [from, to], or None when unparseable or inverted."""
  try:
    start, end = date.fromisoformat(from_), date.fromisoformat(to)
  except ValueError:
    return None
  if start > end:
    return None
  return (end - start).days + 1


# API request contract. The v1 route and the MCP operations (lib/operations/salary-employee-setup.ts) validate with
# these, so the two doors accept exactly the same days. The dashboard forms keep their own Swedish-worded schemas in
# api.common.api_schemas.salary (UpsertWorkedDaySchema, BatchUpsertWorkedDaysSchema, WorkedHoursRangeQuerySchema).

type _ApiIsoDate = Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$", "Expected YYYY-MM-DD date format")]
type _ApiTimeString = Annotated[ZString, regex(r"^\d{2}:\d{2}(:\d{2})?$", "Expected HH:MM or HH:MM:SS time format")]


class ApiWorkedDaysRangeSchema(ZodModel):
  """An inclusive date range: the list, and the range delete."""

  from_: _ApiIsoDate = Field(alias="from", description="YYYY-MM-DD. First day of the range (inclusive). Required.")
  to: _ApiIsoDate = Field(description="YYYY-MM-DD. Last day of the range (inclusive), not before from. Required.")

  @zod_refine
  def _refine(self) -> "ApiWorkedDaysRangeSchema":
    ctx = RefineCtx()
    if not self.from_ <= self.to:
      ctx.add("from must be <= to", ["from"])
    ctx.done()
    return self


class ApiWorkedDaySchema(ZodModel):
  """One day of an API upsert: UpsertWorkedDaySchema's validators minus salary_run_employee_id (the run link is set by
  the dashboard, never by an API caller). hours is required: there is no "assume a full day" default on the API."""

  work_date: _ApiIsoDate
  hours: Annotated[ZNumber, gt(0), lte(24)]
  # Optional shift window feeding the shift-premium engine (without it, a default 08:00-17:00 day shift). Both or
  # neither.
  start_time: _ApiTimeString = OMIT
  end_time: _ApiTimeString = OMIT
  notes: Annotated[ZString, max_len(2000)] = OMIT

  @zod_refine
  def _refine(self) -> "ApiWorkedDaySchema":
    ctx = RefineCtx()
    if not ((self.start_time is None and self.end_time is None) or (self.start_time is not None and self.end_time is not None)):
      ctx.add("Provide both start_time and end_time, or neither.", ["start_time"])
    ctx.done()
    return self


class ApiWorkedDaysUpsertSchema(ZodModel):
  """The API upsert body: 1..92 explicit days."""

  days: Annotated[list[ApiWorkedDaySchema], min_len(1), max_len(WORKED_DAYS_RANGE_MAX_DAYS)]


def _db_details(error: DBAPIError) -> dict[str, Any]:
  return {"message": db_message(error), "pg_code": sqlstate(error)}


async def assert_worked_days_employee(session: AsyncSession, company_id: Any, employee_id: str) -> dict[str, Any]:
  result = await attempt(
    session, "SELECT id FROM employees WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": employee_id, "c": company_id}
  )
  if result.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(result.error)}
  if not result.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  return {"ok": True, "data": {"id": str(result.rows[0]["id"])}}


def map_worked_days_write_error(error: DBAPIError) -> dict[str, Any]:
  details = _db_details(error)
  code = sqlstate(error)
  if code == "42501":
    return {"code": "DB_PERMISSION_DENIED", "details": details}
  if "Total tid" in details["message"]:
    return {"code": "WORKED_HOURS_CONFLICT", "details": details}
  if code == "23514":
    return {"code": "VALIDATION_ERROR", "details": details}
  return {"code": "INTERNAL_ERROR", "details": details}


def _to_row(day: dict[str, Any], company_id: Any, employee_id: str) -> dict[str, Any]:
  return {
    "company_id": str(company_id),
    "employee_id": employee_id,
    "work_date": day["work_date"],
    "hours": day["hours"],
    "notes": day.get("notes"),
    "salary_run_employee_id": day.get("salary_run_employee_id"),
    "start_time": day.get("start_time"),
    "end_time": day.get("end_time"),
  }


async def list_worked_days(session: AsyncSession, *, company_id: Any, employee_id: str, from_: str, to: str) -> dict[str, Any]:
  emp = await assert_worked_days_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  result = await attempt(
    session,
    f"SELECT {_COLUMNS} FROM salary_worked_days WHERE company_id = :c AND employee_id = CAST(:e AS uuid) "
    + "AND work_date >= CAST(CAST(:f AS text) AS date) AND work_date <= CAST(CAST(:t AS text) AS date) ORDER BY work_date ASC",
    {"c": company_id, "e": employee_id, "f": from_, "t": to},
  )
  if result.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(result.error)}
  return {"ok": True, "data": json_rows(result)}


async def replace_worked_day(session: AsyncSession, *, company_id: Any, employee_id: str, day: dict[str, Any]) -> dict[str, Any]:
  """Delete-then-insert of one day (the dashboard POST)."""
  emp = await assert_worked_days_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  locked = await assert_register_dates_unlocked(session, company_id, [day["work_date"]])
  if locked:
    return locked
  deleted = await attempt(
    session,
    "DELETE FROM salary_worked_days WHERE company_id = :c AND employee_id = CAST(:e AS uuid) AND work_date = CAST(CAST(:d AS text) AS date)",
    {"c": company_id, "e": employee_id, "d": day["work_date"]},
  )
  if deleted.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(deleted.error)}
  inserted = await insert_returning(session, "salary_worked_days", _to_row(day, company_id, employee_id))
  if inserted.error is not None:
    return {"ok": False, **map_worked_days_write_error(inserted.error)}
  return {"ok": True, "data": json_rows(inserted)[0]}


async def upsert_worked_days(session: AsyncSession, *, company_id: Any, employee_id: str, days: list[dict[str, Any]], dry_run: bool = False) -> dict[str, Any]:
  emp = await assert_worked_days_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  if len(days) > WORKED_DAYS_RANGE_MAX_DAYS:
    return {"ok": False, "code": "WORKED_DAYS_RANGE_TOO_LARGE", "details": {"count": len(days), "max_days": WORKED_DAYS_RANGE_MAX_DAYS}}
  seen: set[str] = set()
  duplicates: set[str] = set()
  for day in days:
    if day["work_date"] in seen:
      duplicates.add(day["work_date"])
    seen.add(day["work_date"])
  if duplicates:
    return {
      "ok": False,
      "code": "VALIDATION_ERROR",
      "details": {"field": "days", "message": "Each work_date may appear at most once per request.", "duplicate_dates": sorted(duplicates)},
    }
  locked = await assert_register_dates_unlocked(session, company_id, [d["work_date"] for d in days])
  if locked:
    return locked
  rows = [_to_row(d, company_id, employee_id) for d in days]
  if dry_run:
    return {
      "ok": True,
      "data": {
        "count": len(rows),
        "days": [{k: r[k] for k in ("work_date", "hours", "start_time", "end_time", "notes")} for r in rows],
      },
    }
  if not rows:
    return {"ok": True, "data": {"count": 0, "days": []}}
  upserted = await upsert_many_returning(session, "salary_worked_days", rows, on_conflict="employee_id, work_date", returning=_COLUMNS)
  if upserted.error is not None:
    return {"ok": False, **map_worked_days_write_error(upserted.error)}
  stored = json_rows(upserted)
  return {"ok": True, "data": {"count": len(stored), "days": stored}}


async def delete_worked_days_range(session: AsyncSession, *, company_id: Any, employee_id: str, from_: str, to: str, dry_run: bool = False) -> dict[str, Any]:
  emp = await assert_worked_days_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  locked = await assert_register_range_unlocked(session, company_id, from_, to)
  if locked:
    return locked
  where = "company_id = :c AND employee_id = CAST(:e AS uuid) AND work_date >= CAST(CAST(:f AS text) AS date) AND work_date <= CAST(CAST(:t AS text) AS date)"
  params = {"c": company_id, "e": employee_id, "f": from_, "t": to}
  if dry_run:
    counted = await attempt(session, f"SELECT count(*) AS n FROM salary_worked_days WHERE {where}", params)
    if counted.error is not None:
      return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(counted.error)}
    return {"ok": True, "data": {"deleted_count": int(counted.rows[0]["n"])}}
  deleted = await attempt(session, f"DELETE FROM salary_worked_days WHERE {where} RETURNING id", params)
  if deleted.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(deleted.error)}
  return {"ok": True, "data": {"deleted_count": len(deleted.rows)}}
