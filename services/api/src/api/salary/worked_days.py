"""Shared worked-days (arbetade timmar) commands over salary_worked_days (port of src/lib/salary/worked-days.ts).

One row per (employee, work_date). The calculation reads the rows by the run's deviation window, not the pay month, so
hours are registered on the dates they were worked. Every write first checks the register lock
(api.salary.register_locks), dry runs included: days a run in review, approved, paid or booked has read are refused.
Hours on a date a paid or declared run read are late days, written only with `carried_to_run_id`, the next run that is
neither paid nor declared (api.salary.late_days). A write a draft run reads clears its calculation
(api.salary.invalidate_calculation). Results are `{"ok": True, "data": ...}` or `{"ok": False, "code", "details"?}`.
"""

from typing import Annotated, Any

from pydantic import Field
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import days_between_iso
from api.common.zod import OMIT, RefineCtx, ZNumber, ZodModel, ZString, gt, lte, max_len, min_len, regex, zod_refine
from api.money import to_double
from api.salary.invalidate_calculation import WorkedDays, invalidate_run_calculation
from api.salary.late_days import CarriedToRunIdSchema
from api.salary.register_locks import check_register_range_delete, plan_register_upsert
from api.salary.rows import attempt, db_message, insert_returning, json_rows, sqlstate, upsert_many_returning
from api.salary.work_schedule import default_day_hours

WORKED_DAYS_RANGE_MAX_DAYS = 92

_COLUMNS = "id, work_date, hours, start_time, end_time, notes, salary_run_employee_id, carried_to_run_id, created_at, updated_at"


def to_worked_day_resource(row: dict[str, Any]) -> dict[str, Any]:
  """A stored row as the API doors answer it (v1 and MCP): a qualified id, hours as a number, no run link of the
  dashboard's."""
  return {
    "salary_worked_day_id": row["id"],
    "work_date": row["work_date"],
    "hours": to_double(row["hours"]),
    "start_time": row["start_time"],
    "end_time": row["end_time"],
    "notes": row["notes"],
    "carried_to_run_id": row.get("carried_to_run_id"),
    "created_at": row["created_at"],
    "updated_at": row["updated_at"],
  }


def worked_days_range_span(from_: str, to: str) -> int | None:
  """Inclusive day count of [from, to], or None when unparseable or inverted. A day past its month's end counts from the next month, as
  Date.parse reads it."""
  days = days_between_iso(from_, to)
  return int(days) + 1 if days >= 0 else None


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
  carried_to_run_id: CarriedToRunIdSchema = OMIT


def _db_details(error: DBAPIError) -> dict[str, Any]:
  return {"message": db_message(error), "pg_code": sqlstate(error)}


async def assert_worked_days_employee(session: AsyncSession, company_id: Any, employee_id: str) -> dict[str, Any]:
  result = await attempt(
    session,
    "SELECT id, hours_per_week, workdays_per_week FROM employees WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": employee_id, "c": company_id},
  )
  if result.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(result.error)}
  if not result.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  return {"ok": True, "data": json_rows(result)[0]}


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


async def clear_worked_days_calculation(
  session: AsyncSession, company_id: Any, employee_id: str, from_: str, to: str, carried_reader_run_ids: list[str]
) -> dict[str, Any] | None:
  """Clear the calculations that read these days, by window or by carry. None when done, else the failure that stops
  the write."""
  return await invalidate_run_calculation(session, company_id, employee_id=employee_id, days=WorkedDays(from_, to)) or await invalidate_run_calculation(
    session, company_id, employee_id=employee_id, salary_run_ids=carried_reader_run_ids
  )


def _to_row(day: dict[str, Any], company_id: Any, employee_id: str, carried_to_run_id: str | None) -> dict[str, Any]:
  return {
    "company_id": str(company_id),
    "employee_id": employee_id,
    "work_date": day["work_date"],
    "hours": day["hours"],
    "notes": day.get("notes"),
    "salary_run_employee_id": day.get("salary_run_employee_id"),
    "start_time": day.get("start_time"),
    "end_time": day.get("end_time"),
    "carried_to_run_id": carried_to_run_id,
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


async def replace_worked_day(
  session: AsyncSession, *, company_id: Any, employee_id: str, day: dict[str, Any], carried_to_run_id: str | None = None
) -> dict[str, Any]:
  """Delete-then-insert of one day (the dashboard's single-day form): an omitted field means "not set". A day without
  hours is one scheduled day of the employee; a day carried to a later run keeps its carry. `carried_to_run_id`: the
  later run (a draft) that takes the day if a paid or declared run already read its date."""
  emp = await assert_worked_days_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  work_date = day["work_date"]
  planned = await plan_register_upsert(session, company_id, kind="worked", employee_id=employee_id, dates=[work_date], carried_to_run_id=carried_to_run_id)
  if not planned["ok"]:
    return planned
  plan = planned["plan"]
  invalidated = await clear_worked_days_calculation(session, company_id, employee_id, work_date, work_date, plan.carried_reader_run_ids)
  if invalidated is not None:
    return invalidated
  deleted = await attempt(
    session,
    "DELETE FROM salary_worked_days WHERE company_id = :c AND employee_id = CAST(:e AS uuid) AND work_date = CAST(CAST(:d AS text) AS date)",
    {"c": company_id, "e": employee_id, "d": work_date},
  )
  if deleted.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(deleted.error)}
  hours = day["hours"] if day.get("hours") is not None else default_day_hours(emp["data"]["hours_per_week"], emp["data"]["workdays_per_week"])
  inserted = await insert_returning(session, "salary_worked_days", _to_row({**day, "hours": hours}, company_id, employee_id, plan.carried_to.get(work_date)))
  if inserted.error is not None:
    return {"ok": False, **map_worked_days_write_error(inserted.error)}
  return {"ok": True, "data": json_rows(inserted)[0]}


async def upsert_worked_days(
  session: AsyncSession, *, company_id: Any, employee_id: str, days: list[dict[str, Any]], carried_to_run_id: str | None = None, dry_run: bool = False
) -> dict[str, Any]:
  """One statement on the natural key (employee, work_date): a rejected write leaves every stored row as it was. An
  omitted optional field clears the stored value; a day carried to a later run keeps its carry."""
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
  dates = sorted(d["work_date"] for d in days)
  planned = await plan_register_upsert(session, company_id, kind="worked", employee_id=employee_id, dates=dates, carried_to_run_id=carried_to_run_id)
  if not planned["ok"]:
    return planned
  plan = planned["plan"]
  rows = [_to_row(d, company_id, employee_id, plan.carried_to.get(d["work_date"])) for d in days]
  if dry_run:
    return {
      "ok": True,
      "data": {
        "count": len(rows),
        "days": [{k: r[k] for k in ("work_date", "hours", "start_time", "end_time", "notes", "carried_to_run_id")} for r in rows],
      },
    }
  if not rows:
    return {"ok": True, "data": {"count": 0, "days": []}}
  invalidated = await clear_worked_days_calculation(session, company_id, employee_id, dates[0], dates[-1], plan.carried_reader_run_ids)
  if invalidated is not None:
    return invalidated
  upserted = await upsert_many_returning(session, "salary_worked_days", rows, on_conflict="employee_id, work_date", returning=_COLUMNS)
  if upserted.error is not None:
    return {"ok": False, **map_worked_days_write_error(upserted.error)}
  stored = json_rows(upserted)
  return {"ok": True, "data": {"count": len(stored), "days": stored}}


async def delete_worked_days_range(session: AsyncSession, *, company_id: Any, employee_id: str, from_: str, to: str, dry_run: bool = False) -> dict[str, Any]:
  emp = await assert_worked_days_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  checked = await check_register_range_delete(session, company_id, kind="worked", employee_id=employee_id, from_=from_, to=to)
  if not checked["ok"]:
    return checked
  where = "company_id = :c AND employee_id = CAST(:e AS uuid) AND work_date >= CAST(CAST(:f AS text) AS date) AND work_date <= CAST(CAST(:t AS text) AS date)"
  params = {"c": company_id, "e": employee_id, "f": from_, "t": to}
  if dry_run:
    counted = await attempt(session, f"SELECT count(*) AS n FROM salary_worked_days WHERE {where}", params)
    if counted.error is not None:
      return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(counted.error)}
    return {"ok": True, "data": {"deleted_count": int(counted.rows[0]["n"])}}
  invalidated = await clear_worked_days_calculation(session, company_id, employee_id, from_, to, checked["carried_reader_run_ids"])
  if invalidated is not None:
    return invalidated
  deleted = await attempt(session, f"DELETE FROM salary_worked_days WHERE {where} RETURNING id", params)
  if deleted.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(deleted.error)}
  return {"ok": True, "data": {"deleted_count": len(deleted.rows)}}
