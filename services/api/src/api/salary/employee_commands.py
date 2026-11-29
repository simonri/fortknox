"""Shared employee master-data commands for the MCP staged-operation executors create_employee / update_employee
(port of src/lib/salary/employee-commands.ts).

PII contract: these functions never receive a plaintext personnummer. The staging tool validates the caller's input
with CreateEmployeeSchema, encrypts the personnummer at staging time, and pending_operations.params carries only
{personnummer_encrypted, personnummer_last4}. Masked forms for previews and results are derived by decrypting
in-process.

The dashboard route (api.salary.employee_endpoints) and the v1 routes have their own request-shaped handlers; this
module is the executor-facing command layer.

Results are the TS EmployeeCommandResult objects as dicts: `{ok: True, data}` or `{ok: False, code, details?}`.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.context import get_company_entity_type
from api.salary.employee_update_rules import validate_employee_update
from api.salary.employment_rules import EF_OWNER_EMPLOYMENT_ERROR, is_employment_type_allowed_for_entity
from api.salary.jamkning_rules import jamkning_issue_from_db_error, validate_jamkning
from api.salary.payment.bank_account import validate_employee_bank_account
from api.salary.personnummer import decrypt_personnummer, mask_personnummer
from api.salary.rows import db_message, insert_returning, json_rows, select_rows, sqlstate, update_returning

# Columns an executor is allowed to write. Anything else in params is ignored (defense in depth against a tampered
# pending_operations row).
WRITABLE_COLUMNS = frozenset(
  {
    "first_name",
    "last_name",
    "employment_type",
    "employment_start",
    "employment_end",
    "employment_degree",
    "hours_per_week",
    "workdays_per_week",
    "salary_type",
    "monthly_salary",
    "hourly_rate",
    "tax_table_number",
    "tax_column",
    "tax_municipality",
    "is_sidoinkomst",
    "f_skatt_status",
    "clearing_number",
    "bank_account_number",
    "vacation_rule",
    "vacation_days_per_year",
    "semestertillagg_rate",
    "vacation_pay_rate",
    "email",
    "phone",
    "address_line1",
    "postal_code",
    "city",
    "vaxa_stod_eligible",
    "vaxa_stod_start",
    "vaxa_stod_end",
    "jamkning_percentage",
    "jamkning_valid_from",
    "jamkning_valid_to",
    "default_dimensions",
  }
)

_SUMMARY_COLUMNS = "id, first_name, last_name, personnummer, is_active"


def _pick_writable(fields: dict[str, Any]) -> dict[str, Any]:
  """An absent key leaves the column unchanged; None is kept, it clears the column (the update contract, #3008).
  The params come from JSON, so the TS's `undefined` is the absent key."""
  return {key: value for key, value in fields.items() if key in WRITABLE_COLUMNS}


def _validation_error(details: dict[str, Any]) -> dict[str, Any]:
  return {"ok": False, "code": "VALIDATION_ERROR", "details": details}


def _summary(row: dict[str, Any]) -> dict[str, Any]:
  return {
    "employee_id": row["id"],
    "first_name": row["first_name"],
    "last_name": row["last_name"],
    "personnummer_masked": mask_personnummer(decrypt_personnummer(row["personnummer"])),
    "is_active": row["is_active"],
  }


async def create_employee(session: AsyncSession, *, company_id: Any, user_id: Any, staged: dict[str, Any]) -> dict[str, Any]:
  """`staged` (the TS's `input`) is the validated CreateEmployeeSchema fields with the personnummer replaced by the encrypted pair at
  staging time."""
  rest = dict(staged)
  personnummer_encrypted = rest.pop("personnummer_encrypted", None)
  personnummer_last4 = rest.pop("personnummer_last4", None)
  if not personnummer_encrypted or not personnummer_last4:
    return _validation_error({"field": "personnummer_encrypted"})

  fields = _pick_writable(rest)
  if not fields.get("first_name") or not fields.get("last_name") or not fields.get("employment_start"):
    return _validation_error({"message": "first_name, last_name and employment_start are required"})

  # EF owners cannot be on payroll (egna uttag, not lön). The DB trigger is the all-paths backstop; checking here
  # gives a clean error. #782
  entity_type = await get_company_entity_type(session, company_id)
  employment_type = fields.get("employment_type")
  employment_type = "employee" if employment_type is None else employment_type
  if not is_employment_type_allowed_for_entity(entity_type, employment_type):
    return _validation_error({"field": "employment_type", "message": EF_OWNER_EMPLOYMENT_ERROR})

  bank_issues = validate_employee_bank_account(fields.get("clearing_number"), fields.get("bank_account_number"))
  if bank_issues:
    return _validation_error({"issues": [{"field": i.field, "message": i.message} for i in bank_issues]})

  # The staging tool already ran CreateEmployeeSchema, but the executor is the last gate before the row exists: an
  # incomplete beslut must never be stored, since the engine silently ignores it (#2058).
  jamkning_issues = validate_jamkning(fields)
  if jamkning_issues:
    return _validation_error({"field": jamkning_issues[0].field, "message": ". ".join(i.message for i in jamkning_issues)})

  inserted = await insert_returning(
    session,
    "employees",
    {
      "company_id": company_id,
      "user_id": user_id,
      "personnummer": personnummer_encrypted,
      "personnummer_last4": personnummer_last4,
      "employment_type": employment_type,
      **fields,
    },
    returning=_SUMMARY_COLUMNS,
  )
  if inserted.error is not None:
    # The TS narrowed on the error's `constraint`, which supabase-js' PostgrestError never carried: every unique
    # violation answered the duplicate-personnummer code.
    if sqlstate(inserted.error) == "23505":
      return {"ok": False, "code": "EMPLOYEE_DUPLICATE_PERSONNUMMER"}
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(inserted.error)}}

  return {"ok": True, "data": _summary(json_rows(inserted)[0])}


async def update_employee(session: AsyncSession, *, company_id: Any, employee_id: str, patch: dict[str, Any]) -> dict[str, Any]:
  """`patch` is the validated UpdateEmployeeSchema fields. Personnummer is rejected at the tool boundary (identity is
  immutable); it is never accepted here either."""
  if "personnummer" in patch or "personnummer_encrypted" in patch:
    return _validation_error({"field": "personnummer", "message": "Identity is immutable post-create."})

  updates = _pick_writable(patch)
  if not updates:
    return _validation_error({"message": "At least one updatable field is required."})

  found = await select_rows(session, "employees", {"id": employee_id, "company_id": company_id})
  if found.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(found.error)}}
  if not found.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  existing = json_rows(found)[0]

  # Merged-state validation: the same rules, from the same module, as the dashboard and v1 PATCH routes. `updates`
  # keeps explicit nulls (clear) and has no absent (unchanged) keys. #3008
  merged = {**existing, **updates}
  issues = validate_employee_update(existing, updates)
  if issues:
    return _validation_error({"message": ". ".join(i.message for i in issues), "issues": [{"field": i.field, "message": i.message} for i in issues]})

  if "employment_type" in updates:
    entity_type = await get_company_entity_type(session, company_id)
    if not is_employment_type_allowed_for_entity(entity_type, updates["employment_type"]):
      return _validation_error({"field": "employment_type", "message": EF_OWNER_EMPLOYMENT_ERROR})

  updated = await update_returning(session, "employees", updates, {"id": employee_id, "company_id": company_id}, returning=_SUMMARY_COLUMNS)
  if updated.error is not None:
    # The CHECK constraint refused the row (#2256): either the merged-state check above passed against a snapshot
    # another request has since changed, or this is a legacy incomplete row (stored before #2240) whose next edit
    # must complete or clear the beslut. Same VALIDATION_ERROR and sentence as that check, from the merged row.
    jamkning_issue = jamkning_issue_from_db_error(updated.error, merged)
    if jamkning_issue is not None:
      return _validation_error({"field": jamkning_issue.field, "message": jamkning_issue.message})
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(updated.error)}}
  if len(updated.rows) != 1:
    # `.single()` on no row: PGRST116.
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": "JSON object requested, multiple (or no) rows returned"}}

  return {"ok": True, "data": _summary(json_rows(updated)[0])}
