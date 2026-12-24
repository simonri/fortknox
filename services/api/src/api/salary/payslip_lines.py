"""Manual payslip lines on a draft run (port of src/lib/salary/payslip-lines.ts, ported early by salary.api.01 and
brought to f55bc8614 by salary.delta.02), for the dashboard routes, v1 and MCP. Results are `{"ok": True, "data"}` or
`{"ok": False, "code", "details"?}`; a line rule's Swedish reason is details.message.

  - Lines the calculation owns are refused (SALARY_LINE_CALCULATED); a run past draft refuses every write
    (SALARY_RUN_LINE_NOT_DRAFT).
  - account_number is an override only: null books on the default the booking resolves, a retype clears a stored
    account unless the patch sets one, and no row names an account the run books itself (2710-2739).
  - The flags are the type's (line_item_roles), written on every insert and retype.
  - A row's content follows text_rows.validate_payslip_line_content, and no row turns into or out of a text row.
  - The payslip's own Grundlön or Timlön is the calculation's; the other base type is pay on top (crm#1331).
  - settles_variable_vacation_pay (semesterlön för rörliga lönedelar paid with the salary under a central
    kollektivavtal) is recorded in audit_log before the row is written, and is never set by an edit.
  - Every write clears the run's calculation first.
"""

from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from api.money import round_ore_double, to_double
from api.salary.calculated_line_items import is_calculated_line, is_calculated_line_type
from api.salary.invalidate_calculation import invalidate_run_calculation
from api.salary.line_account_override import RUN_COMPUTED_TAX_ACCOUNT_MESSAGE, is_run_computed_tax_account
from api.salary.line_item_roles import is_base_salary_display_line, is_base_salary_line_type, payslip_line_flags
from api.salary.one_off_tax import validate_one_off_tax_line
from api.salary.rows import attempt, db_message, insert_returning, json_row, json_rows, update_returning
from api.salary.sammaloneregeln_kollektivavtal_record import record_variable_vacation_pay_kollektivavtal
from api.salary.text_rows import TEXT_ROW_RETYPE_MESSAGE, is_text_row, normalize_text_row, validate_payslip_line_content
from api.salary.vacation_category import validate_vacation_category_line

LINE_COLUMNS = (
  "id, salary_run_employee_id, company_id, item_type, description, quantity, unit_price, amount, is_taxable, is_avgift_basis, "
  + "is_vacation_basis, is_gross_deduction, is_net_deduction, account_number, sort_order, one_off_tax_percent, vacation_category, "
  + "vacation_saved_year, created_at, updated_at"
)

OWN_MONTHLY_SALARY_LINE_MESSAGE = (
  "Grundlönen för en månadsavlönad räknas fram av lönekörningen från månadslönen och visas på raden Grundlön. "
  + "Ändra lönen för den här lönekörningen i stället. Extra timmar läggs som Timlön, ett annat tillägg som Övrigt."
)
OWN_HOURLY_SALARY_LINE_MESSAGE = (
  "Timlönen för en timavlönad räknas fram av lönekörningen från de arbetade timmarna och visas på raden Timlön. "
  + "Ändra timmarna i stället. Extra ersättning med ett annat timpris läggs som Övrigt."
)
VARIABLE_VACATION_PAY_WITH_SALARY_TYPE_MESSAGE = "Bara en rad av typen Semesterersättning kan vara semesterlön på rörliga lönedelar som betalas ut med lönen."
VARIABLE_VACATION_PAY_WITH_SALARY_AMOUNT_MESSAGE = "Semesterlön på rörliga lönedelar som betalas ut med lönen anges som ett belopp över 0 kr."
VARIABLE_VACATION_PAY_WITH_SALARY_RULE_MESSAGE = (
  "Semesterlön på rörliga lönedelar betalas ut med lönen bara för en anställd med sammalöneregeln. "
  + "Med procentregeln ingår de rörliga lönedelarna redan i semesterlönen."
)
VARIABLE_VACATION_PAY_WITH_SALARY_RECORD_MESSAGE = "Bekräftelsen om kollektivavtal kunde inte sparas, så raden lades inte till. Försök igen."
VARIABLE_VACATION_PAY_WITH_SALARY_RETYPE_MESSAGE = (
  "Raden är semesterlön på rörliga lönedelar som betalas ut med lönen enligt kollektivavtal och kan inte byta typ. "
  + "Ta bort raden och lägg till en ny i stället."
)


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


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


def _invalid(field: str, message: str) -> dict[str, Any]:
  return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": field, "message": message}}


def _tax_account_refusal(account_number: Any) -> dict[str, Any] | None:
  """The refusal for an account the run books itself (2710-2739), judged on the account the row would store."""
  if not isinstance(account_number, str) or not is_run_computed_tax_account(account_number):
    return None
  return _invalid("account_number", RUN_COMPUTED_TAX_ACCOUNT_MESSAGE)


async def _own_base_salary_line_refusal(session: AsyncSession, company_id: Any, sre_id: str, item_type: Any) -> dict[str, Any] | None:
  """Refuses a Grundlön/Timlön row of the payslip's own pay type: the calculation prices that pay and never reads the
  row, so a second one would be printed and paid nothing. Judged against the run's snapshot and the employee's current
  pay type, since the next calculation makes the current one the payslip's."""
  if not is_base_salary_line_type(item_type):
    return None
  found = await attempt(
    session,
    "SELECT sre.salary_type AS run_type, e.salary_type AS live_type FROM salary_run_employees sre LEFT JOIN employees e ON e.id = sre.employee_id "
    + "WHERE sre.id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c",
    {"id": sre_id, "c": company_id},
  )
  if found.error is not None:
    return _internal(found.error)
  pay_types = [found.rows[0]["run_type"], found.rows[0]["live_type"]] if found.rows else []
  if not is_base_salary_display_line(item_type, pay_types):
    return None
  return _invalid("item_type", OWN_MONTHLY_SALARY_LINE_MESSAGE if item_type == "monthly_salary" else OWN_HOURLY_SALARY_LINE_MESSAGE)


async def _variable_vacation_pay_refusal(session: AsyncSession, company_id: Any, sre_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
  """Refuses settles_variable_vacation_pay on another type than semesterersättning, on an amount not above zero, or for
  an employee not on sammalöneregeln (procentregeln has the variable pay in its 12 % base already)."""
  if body["item_type"] != "semesterersattning":
    return _invalid("settles_variable_vacation_pay", VARIABLE_VACATION_PAY_WITH_SALARY_TYPE_MESSAGE)
  if not _is_number(body.get("amount")) or not _round_ore(body["amount"]) > 0:
    return _invalid("amount", VARIABLE_VACATION_PAY_WITH_SALARY_AMOUNT_MESSAGE)
  found = await attempt(
    session,
    "SELECT e.vacation_rule FROM salary_run_employees sre LEFT JOIN employees e ON e.id = sre.employee_id "
    + "WHERE sre.id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c",
    {"id": sre_id, "c": company_id},
  )
  if found.error is not None:
    return _internal(found.error)
  if not found.rows or found.rows[0]["vacation_rule"] != "sammaloneregeln":
    return _invalid("settles_variable_vacation_pay", VARIABLE_VACATION_PAY_WITH_SALARY_RULE_MESSAGE)
  return None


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
  own_base = await _own_base_salary_line_refusal(session, company_id, sre["data"]["id"], body["item_type"])
  if own_base:
    return own_base

  text = is_text_row(body)
  flags = payslip_line_flags(body["item_type"])
  amount = body.get("amount")
  # Judged on the amount as stored: 0,004 kr rounds to a 0 kr row.
  content_issue = validate_payslip_line_content({**body, "amount": _round_ore(amount) if _is_number(amount) else amount})
  if content_issue:
    return _invalid(content_issue["field"], content_issue["message"])
  one_off_error = validate_one_off_tax_line({**body, **flags, "amount": amount if amount is not None else 0})
  if one_off_error:
    return _invalid("one_off_tax_percent", one_off_error)
  category_error = validate_vacation_category_line(body)
  if category_error:
    return _invalid("vacation_category", category_error)
  account_number = None if text else body.get("account_number") or None
  tax_account = _tax_account_refusal(account_number)
  if tax_account:
    return tax_account
  # The caller's word that a central kollektivavtal allows it, judged here and recorded before the row is written, under
  # the id the row then gets.
  settles = body.get("settles_variable_vacation_pay") is True
  if settles:
    refusal = await _variable_vacation_pay_refusal(session, company_id, sre["data"]["id"], body)
    if refusal:
      return refusal
  marked_id = str(uuid4()) if settles else None
  row = {
    **({"id": marked_id} if marked_id else {}),
    "salary_run_employee_id": sre["data"]["id"],
    "company_id": str(company_id),
    "item_type": body["item_type"],
    "description": normalize_text_row(body["description"]) if text else body["description"],
    "quantity": body.get("quantity"),
    "unit_price": body.get("unit_price"),
    # A vacation row that carries only its days is stored at 0 kr.
    "amount": 0 if text or amount is None else _round_ore(amount),
    **flags,
    "account_number": account_number,
    "sort_order": body.get("sort_order"),
    "one_off_tax_percent": body.get("one_off_tax_percent"),
    "vacation_category": body.get("vacation_category"),
    "vacation_saved_year": body.get("vacation_saved_year"),
    **({"settles_variable_vacation_pay": True} if settles else {}),
  }
  if dry_run:
    return {"ok": True, "data": {**row, "id": None}}
  invalidated = await invalidate_run_calculation(session, company_id, salary_run_employee_id=sre["data"]["id"])
  if invalidated:
    return invalidated
  # The mark rests on the confirmation, so no marked row ever stands without it.
  if marked_id and not await record_variable_vacation_pay_kollektivavtal(
    session, company_id=company_id, employee_id=sre["data"]["employee_id"], salary_run_id=salary_run_id, salary_line_item_id=marked_id
  ):
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": VARIABLE_VACATION_PAY_WITH_SALARY_RECORD_MESSAGE}}
  created = await insert_returning(session, "salary_line_items", row, returning=LINE_COLUMNS)
  if created.error is not None:
    return _internal(created.error)
  line = json_rows(created)[0]
  return {"ok": True, "data": {**line, "settles_variable_vacation_pay": True} if marked_id else line}


async def _stored_variable_vacation_pay_mark(session: AsyncSession, company_id: Any, line_id: str) -> dict[str, Any]:
  found = await attempt(
    session,
    "SELECT settles_variable_vacation_pay AS mark FROM salary_line_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": line_id, "c": company_id},
  )
  if found.error is not None:
    return _internal(found.error)
  return {"ok": True, "data": bool(found.rows) and found.rows[0]["mark"] is True}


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

  item_type = patch.get("item_type", existing["item_type"])
  retyped = item_type != existing["item_type"]
  if retyped:
    own_base = await _own_base_salary_line_refusal(session, company_id, existing["salary_run_employee_id"], item_type)
    if own_base:
      return own_base
  # A row paid as semesterlön för rörliga lönedelar stays semesterersättning (the DB CHECK), and an edit's answer says
  # it is still marked.
  mark: dict[str, Any] = {}
  if existing["item_type"] == "semesterersattning":
    stored_mark = await _stored_variable_vacation_pay_mark(session, company_id, line_id)
    if not stored_mark["ok"]:
      return stored_mark
    if stored_mark["data"]:
      mark = {"settles_variable_vacation_pay": True}
    if mark and retyped:
      return _invalid("item_type", VARIABLE_VACATION_PAY_WITH_SALARY_RETYPE_MESSAGE)
  text = is_text_row(existing)
  if retyped and is_text_row(patch) != text:
    return _invalid("item_type", TEXT_ROW_RETYPE_MESSAGE)

  # The flags are the type's whatever the patch holds; a retype brings its own.
  updates = {**patch, **payslip_line_flags(item_type)}
  # A stored account belonged to the old item type (a bonus turned into a union deduction must not stay on 7210).
  if retyped and "account_number" not in updates:
    updates["account_number"] = None
  if _is_number(updates.get("amount")):
    updates["amount"] = _round_ore(updates["amount"])
  if text:
    updates["account_number"] = None
    if isinstance(updates.get("description"), str):
      updates["description"] = normalize_text_row(updates["description"])
  # A line leaving the saved pool cannot keep its saved year.
  if "vacation_category" in updates and updates["vacation_category"] != "saved" and "vacation_saved_year" not in updates:
    updates["vacation_saved_year"] = None
  merged = {**existing, **updates}
  # Only when the patch touches what decides it, so an unrelated edit of a 0 kr row stored before the rule existed
  # still goes through. A text row is always checked.
  if text or any(key in updates for key in ("amount", "quantity", "item_type")):
    content_issue = validate_payslip_line_content(merged)
    if content_issue:
      return _invalid(content_issue["field"], content_issue["message"])
  one_off_error = validate_one_off_tax_line(merged)
  if one_off_error:
    return _invalid("one_off_tax_percent", one_off_error)
  category_error = validate_vacation_category_line(merged)
  if category_error:
    return _invalid("vacation_category", category_error)
  # Only an account the patch names, so an unrelated edit of a row stored before the refusal still goes through.
  tax_account = _tax_account_refusal(updates.get("account_number"))
  if tax_account:
    return tax_account
  if dry_run:
    return {"ok": True, "data": {**merged, **mark}}
  invalidated = await invalidate_run_calculation(session, company_id, salary_run_employee_id=existing["salary_run_employee_id"])
  if invalidated:
    return invalidated
  updated = await update_returning(session, "salary_line_items", updates, {"id": line_id, "company_id": company_id}, returning=LINE_COLUMNS)
  if updated.error is not None:
    return _internal(updated.error)
  if len(updated.rows) != 1:
    return {"ok": False, "code": "SALARY_LINE_NOT_FOUND"}
  return {"ok": True, "data": {**json_rows(updated)[0], **mark}}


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
  invalidated = await invalidate_run_calculation(session, company_id, salary_run_employee_id=existing["data"]["line"]["salary_run_employee_id"])
  if invalidated:
    return invalidated
  deleted = await attempt(
    session, "DELETE FROM salary_line_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": line_id, "c": company_id}
  )
  if deleted.error is not None:
    return _internal(deleted.error)
  return {"ok": True, "data": {"deleted": True, "salary_line_item_id": line_id}}
