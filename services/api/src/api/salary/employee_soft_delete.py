"""Soft delete of an employee (port of src/lib/salary/employee-soft-delete.ts): the one rule behind the
dashboard DELETE /salary/employees/{id}, the v1 DELETE /api/v1/companies/{companyId}/employees/{id} and the MCP tool
gnubok_delete_employee.

An employee row is never removed. Past salary runs reference it through salary_run_employees, and those runs'
verifikationer are räkenskapsinformation under BFL 7 kap, so every employee is handled the same way: the row stays
and is_active turns false, which takes the employee out of active rosters and new salary runs. Deactivating an
inactive employee writes nothing (idempotent). A dry run reads and checks and writes nothing.

A legacy row with an incomplete jämkning beslut (stored before #2240) is refused by employees_jamkning_dates_check on
any update, this one included. That refusal is a VALIDATION_ERROR telling the user what to complete or clear, derived
from the row itself, never "not found" or a 500 (#2697).

Outcomes are the TS objects as dicts: `{ok: True, data: {committed, employee, changed?}}`,
`{ok: False, code: 'EMPLOYEE_NOT_FOUND'}`, `{ok: False, code: 'VALIDATION_ERROR', details: {field, message}}`, or
`{ok: False, code: 'INTERNAL_ERROR', cause}` where `cause` is the raw
database error, so each door classifies it the way it classifies any other database failure.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.jamkning_rules import JAMKNING_FIELDS, jamkning_issue_from_db_error
from api.salary.rows import json_rows, select_rows, update_returning

_EMPLOYEE_COLUMNS = ("id", "first_name", "last_name", "is_active")
_COLUMNS = ", ".join((*_EMPLOYEE_COLUMNS, *JAMKNING_FIELDS))


async def soft_delete_employee(session: AsyncSession, *, company_id: Any, employee_id: str, dry_run: bool = False) -> dict[str, Any]:
  found = await select_rows(session, "employees", {"company_id": company_id, "id": employee_id}, columns=_COLUMNS)
  if found.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "cause": found.error}
  if not found.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  row = json_rows(found)[0]
  employee = {key: row[key] for key in _EMPLOYEE_COLUMNS}

  if dry_run:
    return {"ok": True, "data": {"committed": False, "employee": employee}}

  # Already inactive: nothing to write.
  if not employee["is_active"]:
    return {"ok": True, "data": {"committed": True, "employee": employee, "changed": False}}

  updated = await update_returning(session, "employees", {"is_active": False}, {"company_id": company_id, "id": employee_id}, returning="id")
  if updated.error is not None:
    issue = jamkning_issue_from_db_error(updated.error, row)
    if issue is not None:
      return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": issue.field, "message": issue.message}}
    return {"ok": False, "code": "INTERNAL_ERROR", "cause": updated.error}

  return {"ok": True, "data": {"committed": True, "employee": employee, "changed": True}}
