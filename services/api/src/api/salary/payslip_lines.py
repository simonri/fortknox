"""Manual payslip lines on a draft run (port of src/lib/salary/payslip-lines.ts, ported early by salary.api.01), for
the dashboard routes, v1 and MCP. Lines the calculation owns are refused (SALARY_LINE_CALCULATED); a run past draft
refuses every write (SALARY_RUN_LINE_NOT_DRAFT). Results are `{"ok": True, "data"}` or `{"ok": False, "code",
"details"?}`.
"""

from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.money import round_ore_double, to_double
from api.salary.account_mapping import get_line_item_account
from api.salary.calculated_line_items import is_calculated_line, is_calculated_line_type
from api.salary.one_off_tax import validate_one_off_tax_line
from api.salary.rows import attempt, db_message, insert_returning, json_row, json_rows, update_returning
from api.salary.vacation_category import validate_vacation_category_line

LINE_COLUMNS = (
  "id, salary_run_employee_id, company_id, item_type, description, quantity, unit_price, amount, is_taxable, is_avgift_basis, "
  + "is_vacation_basis, is_gross_deduction, is_net_deduction, account_number, sort_order, one_off_tax_percent, vacation_category, "
  + "vacation_saved_year, created_at, updated_at"
)


def _round_ore(value: Any) -> Any:
  """roundOre on the amount's double (a Decimal through to_double), so -1.005 is -1.00 as in the TS, not the -1.01
  Postgres' numeric cast would round to."""
  rounded = round_ore_double(to_double(value))
  return int(rounded) if rounded.is_integer() else rounded


def _internal(error: Any) -> dict[str, Any]:
  return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(error)}}


async def assert_run_draft(session: AsyncSession, company_id: Any, salary_run_id: str) -> dict[str, Any]:
  found = await attempt(
    session, "SELECT id, status FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": salary_run_id, "c": company_id}
  )
  if found.error is not None:
    return _internal(found.error)
  if not found.rows:
    return {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}
  status = found.rows[0]["status"]
  if status != "draft":
    return {"ok": False, "code": "SALARY_RUN_LINE_NOT_DRAFT", "details": {"current_status": status}}
  return {"ok": True, "data": {"id": str(found.rows[0]["id"]), "status": status}}


async def resolve_run_employee(session: AsyncSession, company_id: Any, salary_run_id: str, target: dict[str, str]) -> dict[str, Any]:
  """The run employee by `salaryRunEmployeeId` or by `employeeId`."""
  column, value = ("id", target["salaryRunEmployeeId"]) if "salaryRunEmployeeId" in target else ("employee_id", target["employeeId"])
  found = await attempt(
    session,
    "SELECT id, employee_id FROM salary_run_employees WHERE salary_run_id = CAST(CAST(:r AS text) AS uuid) AND company_id = :c "
    + f"AND {column} = CAST(CAST(:v AS text) AS uuid)",
    {"r": salary_run_id, "c": company_id, "v": value},
  )
  if found.error is not None:
    return _internal(found.error)
  if len(found.rows) > 1:
    return _internal(RuntimeError("JSON object requested, multiple (or no) rows returned"))
  if not found.rows:
    return {"ok": False, "code": "SALARY_RUN_EMPLOYEE_NOT_FOUND"}
  return {"ok": True, "data": {"id": str(found.rows[0]["id"]), "employee_id": str(found.rows[0]["employee_id"])}}


async def _load_line_in_run(session: AsyncSession, company_id: Any, salary_run_id: str, line_id: str) -> dict[str, Any]:
  found = await attempt(
    session,
    f"SELECT {', '.join('li.' + c.strip() for c in LINE_COLUMNS.split(','))}, li.calculation_source, li.source_benefit_id, "
    + "li.source_recurring_line_id, sre.salary_run_id AS _run_id FROM salary_line_items li "
    + "LEFT JOIN salary_run_employees sre ON sre.id = li.salary_run_employee_id "
    + "WHERE li.id = CAST(CAST(:id AS text) AS uuid) AND li.company_id = :c",
    {"id": line_id, "c": company_id},
  )
  if found.error is not None:
    return _internal(found.error)
  row = json_row(found.rows[0]) if found.rows else None
  if row is None or row.get("_run_id") != salary_run_id:
    return {"ok": False, "code": "SALARY_LINE_NOT_FOUND"}
  provenance = {k: row.pop(k) for k in ("calculation_source", "source_benefit_id", "source_recurring_line_id")}
  row.pop("_run_id")
  calculated = is_calculated_line({"item_type": row["item_type"], **provenance})
  return {"ok": True, "data": {"line": row, "calculated": calculated}}


def _calculated_refusal(details: dict[str, Any]) -> dict[str, Any]:
  return {"ok": False, "code": "SALARY_LINE_CALCULATED", "details": details}


async def create_payslip_line(
  session: AsyncSession, *, company_id: Any, salary_run_id: str, target: dict[str, str], body: dict[str, Any], dry_run: bool = False
) -> dict[str, Any]:
  if is_calculated_line_type(body.get("item_type")):
    return _calculated_refusal({"item_type": body.get("item_type")})
  gate = await assert_run_draft(session, company_id, salary_run_id)
  if not gate["ok"]:
    return gate
  sre = await resolve_run_employee(session, company_id, salary_run_id, target)
  if not sre["ok"]:
    return sre
  # Bridge to lib/api/schemas.ts at the f55bc8614 pin (platform.delta.03) until salary brings this file there: the
  # request no longer carries the line flags or, for a text row, an amount. A missing amount is refused (text rows
  # are not ported yet) and the flags keep the previous request defaults.
  if body.get("amount") is None:
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "amount", "message": "Belopp krävs"}}
  body = {"is_taxable": True, "is_avgift_basis": True, "is_vacation_basis": True, "is_gross_deduction": False, "is_net_deduction": False, **body}
  one_off_error = validate_one_off_tax_line(body)
  if one_off_error:
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "one_off_tax_percent", "message": one_off_error}}
  category_error = validate_vacation_category_line(body)
  if category_error:
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "vacation_category", "message": category_error}}
  account_number = body.get("account_number") or get_line_item_account(body["item_type"])
  row = {
    "salary_run_employee_id": sre["data"]["id"],
    "company_id": str(company_id),
    "item_type": body["item_type"],
    "description": body["description"],
    "quantity": body.get("quantity"),
    "unit_price": body.get("unit_price"),
    "amount": _round_ore(body["amount"]),
    "is_taxable": body.get("is_taxable"),
    "is_avgift_basis": body.get("is_avgift_basis"),
    "is_vacation_basis": body.get("is_vacation_basis"),
    "is_gross_deduction": body.get("is_gross_deduction"),
    "is_net_deduction": body.get("is_net_deduction"),
    "account_number": account_number,
    "sort_order": body.get("sort_order"),
    "one_off_tax_percent": body.get("one_off_tax_percent"),
    "vacation_category": body.get("vacation_category"),
    "vacation_saved_year": body.get("vacation_saved_year"),
  }
  if dry_run:
    return {"ok": True, "data": {**row, "id": None}}
  created = await insert_returning(session, "salary_line_items", row, returning=LINE_COLUMNS)
  if created.error is not None:
    return _internal(created.error)
  return {"ok": True, "data": json_rows(created)[0]}


async def update_payslip_line(
  session: AsyncSession, *, company_id: Any, salary_run_id: str, line_id: str, patch: dict[str, Any], dry_run: bool = False
) -> dict[str, Any]:
  if "item_type" in patch and is_calculated_line_type(patch["item_type"]):
    return _calculated_refusal({"salary_line_item_id": line_id, "item_type": patch["item_type"]})
  gate = await assert_run_draft(session, company_id, salary_run_id)
  if not gate["ok"]:
    return gate
  loaded = await _load_line_in_run(session, company_id, salary_run_id, line_id)
  if not loaded["ok"]:
    return loaded
  if loaded["data"]["calculated"]:
    return _calculated_refusal({"salary_line_item_id": line_id, "item_type": loaded["data"]["line"]["item_type"]})
  existing = loaded["data"]["line"]

  updates = dict(patch)
  # payslip-lines.ts rounds a numeric amount with roundOre; a parsed PATCH carries it as a Decimal.
  amount = updates.get("amount")
  if isinstance(amount, int | float | Decimal) and not isinstance(amount, bool):
    updates["amount"] = _round_ore(amount)
  # A line leaving the saved pool cannot keep its saved year.
  if "vacation_category" in updates and updates["vacation_category"] != "saved" and "vacation_saved_year" not in updates:
    updates["vacation_saved_year"] = None
  merged = {**existing, **updates}
  one_off_error = validate_one_off_tax_line(merged)
  if one_off_error:
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "one_off_tax_percent", "message": one_off_error}}
  category_error = validate_vacation_category_line(merged)
  if category_error:
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "vacation_category", "message": category_error}}
  if dry_run:
    return {"ok": True, "data": merged}
  updated = await update_returning(session, "salary_line_items", updates, {"id": line_id, "company_id": company_id}, returning=LINE_COLUMNS)
  if updated.error is not None:
    return _internal(updated.error)
  if len(updated.rows) != 1:
    return {"ok": False, "code": "SALARY_LINE_NOT_FOUND"}
  return {"ok": True, "data": json_rows(updated)[0]}


async def delete_payslip_line(session: AsyncSession, *, company_id: Any, salary_run_id: str, line_id: str, dry_run: bool = False) -> dict[str, Any]:
  gate = await assert_run_draft(session, company_id, salary_run_id)
  if not gate["ok"]:
    return gate
  existing = await _load_line_in_run(session, company_id, salary_run_id, line_id)
  if not existing["ok"]:
    return existing
  if existing["data"]["calculated"]:
    return _calculated_refusal({"salary_line_item_id": line_id, "item_type": existing["data"]["line"]["item_type"]})
  if dry_run:
    return {"ok": True, "data": {"deleted": True, "salary_line_item_id": line_id}}
  deleted = await attempt(
    session, "DELETE FROM salary_line_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": line_id, "c": company_id}
  )
  if deleted.error is not None:
    return _internal(deleted.error)
  return {"ok": True, "data": {"deleted": True, "salary_line_item_id": line_id}}
