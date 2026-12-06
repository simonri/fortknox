"""Shared employee recurring-line commands over employee_recurring_lines (port of
src/lib/salary/employee-recurring-lines.ts, ported early by salary.api.01), for the dashboard routes, v1 and MCP.

A referenced line (salary_line_items.source_recurring_line_id is a NO ACTION key) cannot be hard deleted: the delete
falls back to switching it off. Failures carry a registry code, wire-safe details and the raw database error as
`cause`.
"""

from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.api_schemas.salary import RECURRING_LINE_PERIOD_ORDER_MESSAGE
from api.common.invariants.account_number import ACCOUNT_NUMBER_MESSAGE, is_account_number
from api.money import round_ore_double
from api.salary.recurring_lines import validate_recurring_line_amount
from api.salary.rows import attempt, insert_returning, json_rows, sqlstate, update_returning

RECURRING_LINE_COLUMNS = (
  "id, employee_id, company_id, user_id, item_type, description, amount, account_number, valid_from, valid_to, metadata, is_active, created_at, updated_at"
)


def _validation_failure(field: str, message: str) -> dict[str, Any]:
  return {"ok": False, "code": "VALIDATION_ERROR", "details": {"issues": [{"field": field, "message": message}]}}


def _line_not_found(line_id: str) -> dict[str, Any]:
  return {"ok": False, "code": "NOT_FOUND", "details": {"resource": "employee_recurring_line", "employee_recurring_line_id": line_id}}


def _db_failure(error: DBAPIError, code: str = "INTERNAL_ERROR") -> dict[str, Any]:
  return {"ok": False, "code": code, "details": {"pg_code": sqlstate(error)}, "cause": error}


def _map_write_error(error: DBAPIError) -> dict[str, Any]:
  if sqlstate(error) == "42501":
    return _db_failure(error, "DB_PERMISSION_DENIED")
  if sqlstate(error) == "23514":
    return _db_failure(error, "VALIDATION_ERROR")
  return _db_failure(error)


async def _assert_employee(session: AsyncSession, company_id: Any, employee_id: str) -> dict[str, Any]:
  result = await attempt(
    session, "SELECT id FROM employees WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": employee_id, "c": company_id}
  )
  if result.error is not None:
    return _db_failure(result.error)
  if not result.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  return {"ok": True, "data": {"id": str(result.rows[0]["id"])}}


def _period_failure(valid_from: str | None, valid_to: str | None) -> dict[str, Any] | None:
  """Inclusive bound; an open-ended line (null valid_to) is always legal."""
  if valid_from is not None and valid_to is not None and valid_to < valid_from:
    return _validation_failure("valid_to", RECURRING_LINE_PERIOD_ORDER_MESSAGE)
  return None


def _account_failure(account_number: str | None) -> dict[str, Any] | None:
  """Mirrors employee_recurring_lines_account_format: four digits or null."""
  if account_number is None:
    return None
  if not is_account_number(account_number):
    return _validation_failure("account_number", ACCOUNT_NUMBER_MESSAGE)
  return None


def _amount_failure(item_type: str, amount: float | None) -> dict[str, Any] | None:
  message = validate_recurring_line_amount(item_type, amount)
  return _validation_failure("amount", message) if message else None


def _round_ore(amount: Any) -> Any:
  rounded = round_ore_double(float(amount))
  return int(rounded) if rounded.is_integer() else rounded


async def list_employee_recurring_lines(session: AsyncSession, *, company_id: Any, employee_id: str, is_active: bool | None = None) -> dict[str, Any]:
  emp = await _assert_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  sql = f"SELECT {RECURRING_LINE_COLUMNS} FROM employee_recurring_lines WHERE employee_id = CAST(:e AS uuid) AND company_id = :c"
  params: dict[str, Any] = {"e": employee_id, "c": company_id}
  if is_active is not None:
    sql += " AND is_active = :active"
    params["active"] = is_active
  result = await attempt(session, sql + " ORDER BY valid_from DESC", params)
  if result.error is not None:
    return _db_failure(result.error)
  return {"ok": True, "data": json_rows(result)}


async def create_employee_recurring_line(
  session: AsyncSession, *, company_id: Any, employee_id: str, user_id: Any, body: dict[str, Any], dry_run: bool = False
) -> dict[str, Any]:
  invalid = (
    _amount_failure(body["item_type"], body.get("amount"))
    or _period_failure(body["valid_from"], body.get("valid_to"))
    or _account_failure(body.get("account_number"))
  )
  if invalid:
    return invalid
  emp = await _assert_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  row = {
    "employee_id": employee_id,
    "company_id": str(company_id),
    "user_id": str(user_id),
    "item_type": body["item_type"],
    "description": body["description"],
    "amount": _round_ore(body.get("amount") or 0),  # a text row has no amount: omitted is 0 (f55bc8614 pin)
    "account_number": body.get("account_number"),
    "valid_from": body["valid_from"],
    "valid_to": body.get("valid_to"),
    "metadata": body.get("metadata") if body.get("metadata") is not None else {},
    "is_active": True if body.get("is_active") is None else body["is_active"],
  }
  if dry_run:
    return {"ok": True, "data": {**row, "id": None, "created_at": None, "updated_at": None}}
  inserted = await insert_returning(session, "employee_recurring_lines", row, returning=RECURRING_LINE_COLUMNS)
  if inserted.error is not None:
    return _map_write_error(inserted.error)
  return {"ok": True, "data": json_rows(inserted)[0]}


_UPDATABLE = ("description", "amount", "account_number", "valid_from", "valid_to", "metadata", "is_active")


async def update_employee_recurring_line(
  session: AsyncSession, *, company_id: Any, employee_id: str, line_id: str, patch: dict[str, Any], dry_run: bool = False
) -> dict[str, Any]:
  fetched = await attempt(
    session,
    f"SELECT {RECURRING_LINE_COLUMNS} FROM employee_recurring_lines WHERE id = CAST(CAST(:id AS text) AS uuid) "
    + "AND employee_id = CAST(CAST(:e AS text) AS uuid) AND company_id = :c",
    {"id": line_id, "e": employee_id, "c": company_id},
  )
  if fetched.error is not None:
    return _db_failure(fetched.error)
  if not fetched.rows:
    return _line_not_found(line_id)
  existing = json_rows(fetched)[0]

  if patch.get("amount") is not None:
    invalid = _amount_failure(existing["item_type"], patch["amount"])
    if invalid:
      return invalid
  merged_from = patch.get("valid_from") if patch.get("valid_from") is not None else existing.get("valid_from")
  merged_to = patch["valid_to"] if "valid_to" in patch else existing.get("valid_to")
  invalid_period = _period_failure(merged_from, merged_to)
  if invalid_period:
    return invalid_period
  invalid_account = _account_failure(patch.get("account_number"))
  if invalid_account:
    return invalid_account

  updates: dict[str, Any] = {}
  for key in _UPDATABLE:
    if key in patch:
      updates[key] = _round_ore(patch[key]) if key == "amount" and patch[key] is not None else patch[key]
  if not updates:
    return {"ok": True, "data": existing}
  if dry_run:
    return {"ok": True, "data": {**existing, **updates}}

  updated = await update_returning(
    session, "employee_recurring_lines", updates, {"id": line_id, "employee_id": employee_id, "company_id": company_id}, returning=RECURRING_LINE_COLUMNS
  )
  if updated.error is not None:
    if sqlstate(updated.error) == "23514":
      return {**_validation_failure("valid_to", RECURRING_LINE_PERIOD_ORDER_MESSAGE), "cause": updated.error}
    return _map_write_error(updated.error)
  if len(updated.rows) != 1:
    return _line_not_found(line_id)
  return {"ok": True, "data": json_rows(updated)[0]}


async def delete_employee_recurring_line(session: AsyncSession, *, company_id: Any, employee_id: str, line_id: str, dry_run: bool = False) -> dict[str, Any]:
  params = {"id": line_id, "e": employee_id, "c": company_id}
  where = "id = CAST(CAST(:id AS text) AS uuid) AND employee_id = CAST(CAST(:e AS text) AS uuid) AND company_id = :c"
  if dry_run:
    existing = await attempt(session, f"SELECT id FROM employee_recurring_lines WHERE {where}", params)
    if existing.error is not None:
      return _db_failure(existing.error)
    if not existing.rows:
      return _line_not_found(line_id)
    counted = await attempt(
      session,
      "SELECT count(*) AS n FROM salary_line_items WHERE company_id = :c AND source_recurring_line_id = CAST(CAST(:id AS text) AS uuid)",
      {"c": company_id, "id": line_id},
    )
    if counted.error is not None:
      return _db_failure(counted.error)
    if int(counted.rows[0]["n"]) > 0:
      return {"ok": True, "data": {"id": line_id, "deleted": False, "deactivated": True}}
    return {"ok": True, "data": {"id": line_id, "deleted": True}}

  deleted = await attempt(session, f"DELETE FROM employee_recurring_lines WHERE {where} RETURNING id", params)
  if deleted.error is not None and sqlstate(deleted.error) != "23503":
    return _db_failure(deleted.error)
  if deleted.error is not None:
    # Referenced by a payslip line: keep the row and switch it off.
    deactivated = await attempt(session, f"UPDATE employee_recurring_lines SET is_active = false WHERE {where}", params)
    if deactivated.error is not None:
      return _db_failure(deactivated.error)
    return {"ok": True, "data": {"id": line_id, "deleted": False, "deactivated": True}}
  if not deleted.rows:
    return _line_not_found(line_id)
  return {"ok": True, "data": {"id": line_id, "deleted": True}}
