"""Cutover opening balances per employee (port of src/lib/salary/opening-balances.ts, ported early by salary.api.01),
shared by the dashboard route, v1 and MCP.

A row is locked once a booked run includes the employee (the DB trigger refuses the write too). Results are
`{"ok": True, "data": ...}` or `{"ok": False, "code", "details"?, "itemErrors"?}`.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.money import round_ore_double
from api.salary.invalidate_calculation import invalidate_run_calculation
from api.salary.rows import attempt, db_message, json_rows, sqlstate, upsert_many_returning

ROW_COLUMNS = (
  "id, employee_id, cutover_date, ytd_gross, ytd_tax, ytd_net, vacation_paid_days_remaining, vacation_days_taken_this_year, "
  + "vacation_saved_days_by_year, opening_semester_liability, opening_semester_liability_avgifter, karens_periods_adjustment, "
  + "vacation_as_of_date, vacation_unpaid_days_remaining, vacation_advance_days_remaining, vacation_extra_paid_days_remaining, "
  + "opening_advance_vacation_debt, created_at, updated_at"
)


def _round_ore(value: Any) -> Any:
  rounded = round_ore_double(float(value))
  return int(rounded) if rounded.is_integer() else rounded


async def get_locking_runs(session: AsyncSession, company_id: Any, employee_ids: list[str]) -> dict[str, Any]:
  """employee_id -> the booked run that locks its opening balances (the first by payslip id)."""
  if not employee_ids:
    return {"ok": True, "data": {}}
  result = await attempt(
    session,
    "SELECT sre.employee_id, sr.id AS run_id FROM salary_run_employees sre JOIN salary_runs sr ON sr.id = sre.salary_run_id "
    + "WHERE sre.company_id = :c AND sr.status = 'booked' AND sre.employee_id::text = ANY(CAST(:ids AS text[])) ORDER BY sre.id",
    {"c": company_id, "ids": list(employee_ids)},
  )
  if result.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(result.error)}}
  locks: dict[str, str] = {}
  for row in result.rows:
    locks.setdefault(str(row["employee_id"]), str(row["run_id"]))
  return {"ok": True, "data": locks}


def _to_row(raw: dict[str, Any], locks: dict[str, str]) -> dict[str, Any]:
  rest = {k: v for k, v in raw.items() if k != "id"}
  employee_id = rest.get("employee_id")
  out = {**rest, "employee_opening_balances_id": raw.get("id"), "locked": employee_id in locks, "locked_by_run_id": locks.get(employee_id)}
  out["created_at"] = raw.get("created_at")
  out["updated_at"] = raw.get("updated_at")
  return out


async def get_opening_balances(session: AsyncSession, *, company_id: Any, employee_id: str) -> dict[str, Any]:
  employee = await attempt(
    session, "SELECT id FROM employees WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": employee_id, "c": company_id}
  )
  if employee.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(employee.error)}}
  if not employee.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  found = await attempt(
    session,
    f"SELECT {ROW_COLUMNS} FROM employee_opening_balances WHERE company_id = :c AND employee_id = CAST(:e AS uuid)",
    {"c": company_id, "e": employee_id},
  )
  if found.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(found.error)}}
  if not found.rows:
    return {"ok": True, "data": None}
  locks = await get_locking_runs(session, company_id, [employee_id])
  if not locks["ok"]:
    return locks
  return {"ok": True, "data": _to_row(json_rows(found)[0], locks["data"])}


async def set_opening_balances_bulk(
  session: AsyncSession, *, company_id: Any, user_id: Any, items: list[dict[str, Any]], dry_run: bool = False
) -> dict[str, Any]:
  if not items:
    return {"ok": True, "data": {"count": 0, "rows": []}}

  employee_ids = [i["employee_id"] for i in items]
  duplicates = [eid for idx, eid in enumerate(employee_ids) if employee_ids.index(eid) != idx]
  if duplicates:
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"message": "Duplicate employee_id in items", "duplicates": duplicates}}

  employees = await attempt(
    session,
    "SELECT id, employment_start, is_active FROM employees WHERE company_id = :c AND id::text = ANY(CAST(:ids AS text[]))",
    {"c": company_id, "ids": employee_ids},
  )
  if employees.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(employees.error)}}
  employee_by_id = {e["id"]: e for e in json_rows(employees)}

  locks = await get_locking_runs(session, company_id, employee_ids)
  if not locks["ok"]:
    return locks
  lock_map: dict[str, str] = locks["data"]

  item_errors: list[dict[str, Any]] = []
  for index, item in enumerate(items):
    employee = employee_by_id.get(item["employee_id"])
    if employee is None:
      item_errors.append({"index": index, "employee_id": item["employee_id"], "code": "EMPLOYEE_NOT_FOUND", "message": "Employee not found in this company."})
      continue
    if not employee["is_active"]:
      item_errors.append(
        {
          "index": index,
          "employee_id": item["employee_id"],
          "code": "EMPLOYEE_NOT_FOUND",
          "message": "Employee is inactive; opening balances are for active employees.",
        }
      )
      continue
    if employee["employment_start"] > item["cutover_date"]:
      item_errors.append(
        {
          "index": index,
          "employee_id": item["employee_id"],
          "code": "VALIDATION_ERROR",
          "message": f"cutover_date must be on or after employment_start ({employee['employment_start']}).",
        }
      )
      continue
    if item["employee_id"] in lock_map:
      item_errors.append(
        {
          "index": index,
          "employee_id": item["employee_id"],
          "code": "OPENING_BALANCES_LOCKED",
          "message": f"Locked by booked salary run {lock_map[item['employee_id']]}.",
        }
      )

  if item_errors:
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"item_errors": item_errors}, "itemErrors": item_errors}

  def nullish(item: dict[str, Any], key: str, fallback: Any) -> Any:
    return fallback if item.get(key) is None else item[key]

  rows = [
    {
      "company_id": str(company_id),
      "employee_id": item["employee_id"],
      "cutover_date": item["cutover_date"],
      "ytd_gross": _round_ore(item["ytd_gross"]),
      "ytd_tax": _round_ore(item["ytd_tax"]),
      "ytd_net": None if item.get("ytd_net") is None else _round_ore(item["ytd_net"]),
      "vacation_paid_days_remaining": item["vacation_paid_days_remaining"],
      "vacation_days_taken_this_year": item["vacation_days_taken_this_year"],
      "vacation_saved_days_by_year": item["vacation_saved_days_by_year"],
      "opening_semester_liability": _round_ore(item["opening_semester_liability"]),
      "opening_semester_liability_avgifter": _round_ore(item["opening_semester_liability_avgifter"]),
      "karens_periods_adjustment": item["karens_periods_adjustment"],
      "vacation_as_of_date": item.get("vacation_as_of_date"),
      "vacation_unpaid_days_remaining": nullish(item, "vacation_unpaid_days_remaining", 0),
      "vacation_advance_days_remaining": nullish(item, "vacation_advance_days_remaining", 0),
      "vacation_extra_paid_days_remaining": nullish(item, "vacation_extra_paid_days_remaining", 0),
      "opening_advance_vacation_debt": _round_ore(nullish(item, "opening_advance_vacation_debt", 0)),
      "updated_by": str(user_id),
    }
    for item in items
  ]

  if dry_run:
    return {
      "ok": True,
      "data": {"count": len(rows), "rows": [_to_row({"id": None, **r, "created_at": None, "updated_at": None}, lock_map) for r in rows]},
    }

  existing = await attempt(
    session,
    "SELECT employee_id, created_by FROM employee_opening_balances WHERE company_id = :c AND employee_id::text = ANY(CAST(:ids AS text[]))",
    {"c": company_id, "ids": employee_ids},
  )
  if existing.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(existing.error)}}
  created_by = {str(r["employee_id"]): (str(r["created_by"]) if r["created_by"] is not None else None) for r in existing.rows}

  # The karens adjustment and the YTD carry-in are inputs of a draft run.
  invalidated = await invalidate_run_calculation(session, company_id, employee_id=employee_ids)
  if invalidated is not None:
    return invalidated

  upserted = await upsert_many_returning(
    session,
    "employee_opening_balances",
    [{**r, "created_by": created_by.get(r["employee_id"]) or str(user_id)} for r in rows],
    on_conflict="company_id, employee_id",
    returning=ROW_COLUMNS,
  )
  if upserted.error is not None:
    if sqlstate(upserted.error) == "23514" or "låsta" in db_message(upserted.error):
      return {"ok": False, "code": "OPENING_BALANCES_LOCKED", "details": {"message": db_message(upserted.error)}}
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(upserted.error)}}
  result_rows = [_to_row(r, lock_map) for r in json_rows(upserted)]
  return {"ok": True, "data": {"count": len(result_rows), "rows": result_rows}}
