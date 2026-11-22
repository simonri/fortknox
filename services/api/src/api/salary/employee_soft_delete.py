"""Soft delete of an employee (port of src/lib/salary/employee-soft-delete.ts): the one rule behind the v1
DELETE /api/v1/companies/{companyId}/employees/{id} and the MCP tool gnubok_delete_employee.

An employee row is never removed. Past salary runs reference it through salary_run_employees, and those runs'
verifikationer are räkenskapsinformation under BFL 7 kap, so every employee is handled the same way: the row stays
and is_active turns false, which takes the employee out of active rosters and new salary runs. Deactivating an
inactive employee writes nothing (idempotent). A dry run reads and checks and writes nothing.

The dashboard route (DELETE /salary/employees/{id}) performs the same soft delete itself, with its own error copy.

Outcomes are the TS objects as dicts: `{ok: True, data: {committed, employee, changed?}}`,
`{ok: False, code: 'EMPLOYEE_NOT_FOUND'}`, or `{ok: False, code: 'INTERNAL_ERROR', cause}` where `cause` is the raw
database error, so each door classifies it the way it classifies any other database failure.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.rows import json_rows, select_rows, update_returning

_COLUMNS = "id, first_name, last_name, is_active"


async def soft_delete_employee(session: AsyncSession, *, company_id: Any, employee_id: str, dry_run: bool = False) -> dict[str, Any]:
  found = await select_rows(session, "employees", {"company_id": company_id, "id": employee_id}, columns=_COLUMNS)
  if found.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "cause": found.error}
  if not found.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  employee = json_rows(found)[0]

  if dry_run:
    return {"ok": True, "data": {"committed": False, "employee": employee}}

  # Already inactive: nothing to write.
  if not employee["is_active"]:
    return {"ok": True, "data": {"committed": True, "employee": employee, "changed": False}}

  updated = await update_returning(session, "employees", {"is_active": False}, {"company_id": company_id, "id": employee_id}, returning="id")
  if updated.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "cause": updated.error}

  return {"ok": True, "data": {"committed": True, "employee": employee, "changed": True}}
