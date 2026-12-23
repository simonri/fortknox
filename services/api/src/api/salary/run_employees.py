"""A draft salary run's roster: add an employee, set this month's salary or hours, remove an employee (port of
src/lib/salary/run-employees.ts, ported early by salary.api.01 and brought to f55bc8614 by salary.delta.02), shared by
the dashboard routes, v1 and MCP.

In a draft the calculation prices the employee's live pay type, rate, degree and tax table; the row's monthly salary is
the one per-run figure, and it follows a corrected employee salary until one is typed in the run.

Results are `{"ok": True, "data"}` or `{"ok": False, "code", "details"?}`. Amounts are roundOre'd on the doubles the TS
held and written as their Decimals.
"""

import math
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.api_schemas.salary import HOURS_WORKED_MAX, SALARY_OVERRIDE_MAX
from api.money import from_double, round_ore_double, to_double
from api.salary.base_salary_line import refresh_run_employee_salary_type, run_monthly_salary_for
from api.salary.deviation_period import run_deviation_window
from api.salary.invalidate_calculation import invalidate_run_calculation
from api.salary.late_days import late_day_reader_run_ids, late_days_carried_to
from api.salary.line_item_roles import base_salary_line_type, payslip_line_flags
from api.salary.rows import attempt, db_message, insert_returning, json_row, sqlstate, update_returning
from api.salary.work_schedule import degree_adjusted_monthly_salary


def _internal(error: Any, **extra: Any) -> dict[str, Any]:
  return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(error), **extra}}


async def _assert_run_draft_for_roster(session: AsyncSession, company_id: Any, salary_run_id: str) -> dict[str, Any]:
  found = await attempt(
    session,
    "SELECT id, status, period_year, period_month, deviation_period_start, deviation_period_end, corrects_run_id FROM salary_runs "
    + "WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": salary_run_id, "c": company_id},
  )
  if found.error is not None:
    return _internal(found.error)
  if not found.rows:
    return {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}
  run = json_row(found.rows[0])
  if run["status"] != "draft":
    return {"ok": False, "code": "SALARY_RUN_EMPLOYEES_NOT_DRAFT", "details": {"current_status": run["status"]}}
  return {"ok": True, "data": run}


async def add_employee_to_run(
  session: AsyncSession, *, company_id: Any, salary_run_id: str, employee_id: str, hours_worked: Any = None, dry_run: bool = False
) -> dict[str, Any]:
  """Snapshot an active employee onto a draft run with its base salary line (Grundlön / Timlön)."""
  gate = await _assert_run_draft_for_roster(session, company_id, salary_run_id)
  if not gate["ok"]:
    return gate

  found = await attempt(
    session,
    "SELECT id, employment_degree, monthly_salary, hourly_rate, salary_type, employment_type, tax_table_number, tax_column FROM employees "
    + "WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND is_active = true",
    {"id": employee_id, "c": company_id},
  )
  if found.error is not None:
    return _internal(found.error)
  if not found.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  emp = json_row(found.rows[0])

  existing = await attempt(
    session,
    "SELECT id FROM salary_run_employees WHERE salary_run_id = CAST(CAST(:r AS text) AS uuid) AND employee_id = CAST(CAST(:e AS text) AS uuid)",
    {"r": salary_run_id, "e": employee_id},
  )
  if existing.error is not None:
    return _internal(existing.error)
  if len(existing.rows) > 1:
    return _internal(RuntimeError("JSON object requested, multiple (or no) rows returned"))
  if existing.rows:
    return {"ok": False, "code": "SALARY_RUN_EMPLOYEE_DUPLICATE", "details": {"salary_run_employee_id": str(existing.rows[0]["id"])}}

  snapshot = {
    "salary_run_id": salary_run_id,
    "employee_id": emp["id"],
    "company_id": str(company_id),
    "employment_degree": emp["employment_degree"],
    "monthly_salary": run_monthly_salary_for(emp),
    "salary_type": emp["salary_type"],
    "hours_worked": hours_worked,
    "tax_table_number": emp["tax_table_number"],
    "tax_column": emp["tax_column"],
  }
  if dry_run:
    return {"ok": True, "data": {**snapshot, "id": None}}

  inserted = await insert_returning(session, "salary_run_employees", snapshot)
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      return {"ok": False, "code": "SALARY_RUN_EMPLOYEE_DUPLICATE"}
    return _internal(inserted.error)
  sre = json_row(inserted.rows[0])

  monthly = emp["salary_type"] == "monthly"
  base_type = base_salary_line_type(emp["salary_type"])
  base_amount = (
    degree_adjusted_monthly_salary(emp["monthly_salary"], emp["employment_degree"])
    if monthly
    else round_ore_double((to_double(emp["hourly_rate"]) if emp["hourly_rate"] else 0.0) * (to_double(hours_worked) if hours_worked else 0.0))
  )
  line = await insert_returning(
    session,
    "salary_line_items",
    {
      "salary_run_employee_id": sre["id"],
      "company_id": str(company_id),
      "item_type": base_type,
      "description": "Grundlön" if monthly else "Timlön",
      "quantity": hours_worked if emp["salary_type"] == "hourly" else None,
      "unit_price": emp["hourly_rate"] if emp["salary_type"] == "hourly" else None,
      "amount": from_double(base_amount),
      **payslip_line_flags(base_type),
      "account_number": None,
      "sort_order": 0,
    },
    returning="id",
  )
  if line.error is not None:
    return _internal(line.error)
  return {"ok": True, "data": sre}


def _finite(value: Any) -> bool:
  try:
    return math.isfinite(to_double(value))
  except (TypeError, ValueError, ArithmeticError):
    return False


async def set_run_employee_salary(
  session: AsyncSession,
  *,
  company_id: Any,
  salary_run_id: str,
  employee_id: str,
  monthly_salary: Any = None,
  hours_worked: Any = None,
  has_monthly: bool | None = None,
  has_hours: bool | None = None,
  dry_run: bool = False,
) -> dict[str, Any]:
  """This month's base salary (monthly) or hours (hourly) for one employee on a draft run; clears the calculation."""
  has_monthly = monthly_salary is not None if has_monthly is None else has_monthly
  has_hours = hours_worked is not None if has_hours is None else has_hours
  if has_monthly == has_hours:
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"message": "Pass exactly one of monthly_salary or hours_worked"}}
  if has_monthly and (not _finite(monthly_salary) or to_double(monthly_salary) < 0 or to_double(monthly_salary) > SALARY_OVERRIDE_MAX):
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "monthly_salary", "max": SALARY_OVERRIDE_MAX}}
  if has_hours and (not _finite(hours_worked) or to_double(hours_worked) < 0 or to_double(hours_worked) > HOURS_WORKED_MAX):
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "hours_worked", "max": HOURS_WORKED_MAX}}
  gate = await _assert_run_draft_for_roster(session, company_id, salary_run_id)
  if not gate["ok"]:
    return gate

  found = await attempt(
    session,
    "SELECT sre.id, sre.employee_id, sre.salary_type, sre.employment_degree, sre.monthly_salary, sre.hours_worked, e.salary_type AS live_salary_type "
    + "FROM salary_run_employees sre LEFT JOIN employees e ON e.id = sre.employee_id "
    + "WHERE sre.salary_run_id = CAST(CAST(:r AS text) AS uuid) AND sre.employee_id = CAST(CAST(:e AS text) AS uuid) AND sre.company_id = :c",
    {"r": salary_run_id, "e": employee_id, "c": company_id},
  )
  if found.error is not None:
    return _internal(found.error, code=sqlstate(found.error))
  if not found.rows:
    return {"ok": False, "code": "SALARY_RUN_EMPLOYEE_NOT_FOUND"}
  row = json_row(found.rows[0])
  # The calculation prices the employee's LIVE pay type; the row's is the snapshot from when they joined the run, so an
  # employee moved to another pay type since then is judged on how they are paid now.
  salary_type = row["live_salary_type"] or row["salary_type"]
  if (has_monthly and salary_type != "monthly") or (has_hours and salary_type != "hourly"):
    return {"ok": False, "code": "SALARY_RUN_SALARY_FIELD_MISMATCH", "details": {"salary_type": salary_type}}

  monthly = round_ore_double(to_double(monthly_salary)) if has_monthly else row["monthly_salary"]
  hours = round_ore_double(to_double(hours_worked)) if has_hours else row["hours_worked"]
  hourly_rate: Any = None
  if has_hours:
    window = run_deviation_window(gate["data"])
    worked = await attempt(
      session,
      "SELECT hours FROM salary_worked_days WHERE company_id = :c AND employee_id = CAST(CAST(:e AS text) AS uuid) "
      + "AND work_date >= CAST(CAST(:s AS text) AS date) AND work_date <= CAST(CAST(:t AS text) AS date)",
      {"c": company_id, "e": employee_id, "s": window.start, "t": window.end},
    )
    if worked.error is not None:
      return _internal(worked.error)
    if worked.rows:
      calendar_hours = 0.0
      for day in worked.rows:
        calendar_hours = round_ore_double(calendar_hours + to_double(day["hours"]))
      return {
        "ok": False,
        "code": "SALARY_RUN_HOURS_FROM_CALENDAR",
        "details": {"calendar_hours": from_double(calendar_hours), "period_start": window.start, "period_end": window.end},
      }
    rate = await attempt(
      session, "SELECT hourly_rate FROM employees WHERE id = CAST(CAST(:e AS text) AS uuid) AND company_id = :c", {"e": employee_id, "c": company_id}
    )
    if rate.error is not None:
      return _internal(rate.error)
    hourly_rate = json_row(rate.rows[0])["hourly_rate"] if rate.rows else None
    if hourly_rate is None or not _finite(hourly_rate):
      return {"ok": False, "code": "SALARY_RUN_HOURLY_RATE_MISSING", "details": {"employee_id": employee_id}}

  data = {
    "salary_run_employee_id": row["id"],
    "employee_id": row["employee_id"],
    "salary_type": salary_type,
    "employment_degree": row["employment_degree"],
    "previous_monthly_salary": row["monthly_salary"],
    "monthly_salary": monthly,
    "previous_hours_worked": row["hours_worked"],
    "hours_worked": hours,
    "hourly_rate": hourly_rate,
  }
  if dry_run:
    return {"ok": True, "data": data}

  # This month's salary or hours is an input: approve and book refuse the row until a calculation has run against it.
  invalidated = await invalidate_run_calculation(session, company_id, salary_run_employee_id=row["id"])
  if invalidated:
    return invalidated
  if salary_type != row["salary_type"]:
    # Refresh the stale snapshot and swap the display line before the write below prices it.
    refresh_error = await refresh_run_employee_salary_type(
      session,
      company_id=company_id,
      salary_run_employee_id=row["id"],
      salary_type=salary_type,
      monthly_salary=monthly if has_monthly else 0,
      amount=0,
      quantity=None,
      unit_price=None,
    )
    if refresh_error is not None:
      return _internal(refresh_error, code=sqlstate(refresh_error))

  values = {"hours_worked": hours} if has_hours else {"monthly_salary": monthly}
  updated = await update_returning(session, "salary_run_employees", values, {"id": row["id"], "company_id": company_id}, returning="id")
  if updated.error is not None:
    return _internal(updated.error, code=sqlstate(updated.error))

  # The base line follows; its write error is not read in the TS either.
  if has_monthly:
    base = round_ore_double(to_double(monthly) * (to_double(row["employment_degree"]) / 100))
    await update_returning(
      session,
      "salary_line_items",
      {"amount": from_double(base)},
      {"salary_run_employee_id": row["id"], "company_id": company_id, "item_type": "monthly_salary"},
      returning="id",
    )
  else:
    base = round_ore_double((to_double(hourly_rate) if hourly_rate else 0.0) * (to_double(hours) if hours else 0.0))
    await update_returning(
      session,
      "salary_line_items",
      {"amount": from_double(base), "quantity": hours, "unit_price": hourly_rate},
      {"salary_run_employee_id": row["id"], "company_id": company_id, "item_type": "hourly_salary"},
      returning="id",
    )
  return {"ok": True, "data": data}


async def follow_employee_salary_in_draft_runs(
  session: AsyncSession, *, company_id: Any, employee_id: str, previous: Mapping[str, Any], current: Mapping[str, Any]
) -> dict[str, Any]:
  """A corrected monthly salary on the card reaches the draft runs that still start from the old one (crm#1337): the
  payslip's figure where it equals the previous card salary, and its Grundlön line. A salary set for one month only
  differs from the old card salary and is left alone. `{"ok": True, "data": {"salary_run_employee_ids"}}` or the failure."""
  none = {"ok": True, "data": {"salary_run_employee_ids": []}}
  if current.get("salary_type") != "monthly":
    return none
  previous_salary = round_ore_double(to_double(previous.get("monthly_salary") or 0))
  salary = round_ore_double(to_double(current.get("monthly_salary") or 0))
  if salary == previous_salary or salary <= 0:
    return none

  drafts = await attempt(session, "SELECT id FROM salary_runs WHERE company_id = :c AND status = 'draft'", {"c": company_id})
  if drafts.error is not None:
    return _internal(drafts.error)
  if not drafts.rows:
    return none
  followed = await attempt(
    session,
    "UPDATE salary_run_employees SET monthly_salary = :s WHERE company_id = :c AND employee_id = CAST(CAST(:e AS text) AS uuid) "
    + "AND salary_run_id = ANY(:runs) AND salary_type = 'monthly' AND monthly_salary = :p RETURNING id",
    {"s": from_double(salary), "p": from_double(previous_salary), "c": company_id, "e": str(employee_id), "runs": [r["id"] for r in drafts.rows]},
  )
  if followed.error is not None:
    return _internal(followed.error)
  if not followed.rows:
    return none
  ids = [r["id"] for r in followed.rows]

  # The Grundlön display line, as the per-run salary edit keeps it. Display only (the calculation prices the row's
  # monthly salary and rewrites this line), so a failure here does not undo the salary that now follows.
  await attempt(
    session,
    "UPDATE salary_line_items SET amount = :a WHERE salary_run_employee_id = ANY(:ids) AND company_id = :c AND item_type = 'monthly_salary'",
    {"a": from_double(degree_adjusted_monthly_salary(salary, current.get("employment_degree"))), "ids": ids, "c": company_id},
  )
  return {"ok": True, "data": {"salary_run_employee_ids": [str(i) for i in ids]}}


async def remove_employee_from_run(session: AsyncSession, *, company_id: Any, salary_run_id: str, employee_id: str, dry_run: bool = False) -> dict[str, Any]:
  """Remove an employee from a draft run; their line items cascade."""
  gate = await _assert_run_draft_for_roster(session, company_id, salary_run_id)
  if not gate["ok"]:
    return gate
  found = await attempt(
    session,
    "SELECT id FROM salary_run_employees WHERE salary_run_id = CAST(CAST(:r AS text) AS uuid) AND employee_id = CAST(CAST(:e AS text) AS uuid) "
    + "AND company_id = :c",
    {"r": salary_run_id, "e": employee_id, "c": company_id},
  )
  if found.error is not None:
    return _internal(found.error)
  if not found.rows:
    return {"ok": False, "code": "SALARY_RUN_EMPLOYEE_NOT_FOUND"}

  # Late days carried to this run, or to a run it corrects, are deducted and declared by it alone: without the employee
  # on it no run would take them, so they go first. Dry runs refuse alike.
  try:
    reader_run_ids = await late_day_reader_run_ids(session, company_id, gate["data"])
  except RuntimeError as err:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": str(err)}}
  carried = await late_days_carried_to(session, company_id, employee_id, reader_run_ids)
  if not carried["ok"]:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": carried["message"]}}
  if carried["dates"]:
    return {"ok": False, "code": "SALARY_RUN_EMPLOYEE_HAS_LATE_DAYS", "details": {"late_dates": carried["dates"]}}

  if dry_run:
    return {"ok": True, "data": {"deleted": True, "employee_id": employee_id}}

  # The roster is an input: the run's totals still hold this employee.
  invalidated = await invalidate_run_calculation(session, company_id, salary_run_id=salary_run_id)
  if invalidated:
    return invalidated
  deleted = await attempt(
    session,
    "DELETE FROM salary_run_employees WHERE salary_run_id = CAST(CAST(:r AS text) AS uuid) AND employee_id = CAST(CAST(:e AS text) AS uuid) "
    + "AND company_id = :c",
    {"r": salary_run_id, "e": employee_id, "c": company_id},
  )
  if deleted.error is not None:
    return _internal(deleted.error)
  return {"ok": True, "data": {"deleted": True, "employee_id": employee_id}}
