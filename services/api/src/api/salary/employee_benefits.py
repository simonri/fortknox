"""Shared employee benefit (förmån) commands over employee_benefits (port of src/lib/salary/employee-benefits.ts,
ported early by salary.api.01; the v1 resource mappers come along unchanged).

A row is a standing monthly förmånsvärde; the calculation engine derives one payslip line per active row covering the
run's payment date. The bike benefit is the only type with server-side math. Deletion is a hard delete only while
nothing derives from the row: source_benefit_id is a NO ACTION foreign key, so a referenced row is kept and switched
off (is_active = false) instead (BFL 5 kap 6-7 §, #2695, #2801).

Results are `{"ok": True, "data": ...}` or `{"ok": False, "code", "details"?}`.
"""

import math
from decimal import Decimal
from typing import Annotated, Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.api_schemas.salary import BENEFIT_PERIOD_ORDER_MESSAGE, EmployeeBenefitTypeSchema
from api.common.zod import ZBool, ZMoney, ZodModel, ZString, uuid
from api.salary.benefits import calculate_bike_benefit
from api.salary.invalidate_calculation import invalidate_run_calculation
from api.salary.rows import attempt, db_message, insert_returning, json_rows, sqlstate, update_returning

ANNUAL_MARKET_VALUE_BIKE_ONLY_MESSAGE = "annual_market_value gäller endast cykelförmån"

BENEFIT_COLUMNS = "id, employee_id, benefit_type, description, monthly_value, valid_from, valid_to, metadata, is_active, created_at, updated_at"

_NOT_FOUND_DETAILS = {"resource": "employee_benefit"}


def _db_details(error: DBAPIError) -> dict[str, Any]:
  return {"message": db_message(error), "pg_code": sqlstate(error)}


async def _assert_employee(session: AsyncSession, company_id: Any, employee_id: str) -> dict[str, Any]:
  result = await attempt(
    session, "SELECT id FROM employees WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": employee_id, "c": company_id}
  )
  if result.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(result.error)}
  if not result.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  return {"ok": True, "data": {"id": str(result.rows[0]["id"])}}


def _map_write_error(error: DBAPIError, check_violation: dict[str, str] | None = None) -> dict[str, Any]:
  """42501 -> DB_PERMISSION_DENIED, 23514 -> VALIDATION_ERROR (with the authored field message on update), else
  INTERNAL_ERROR. `details.field` marks a message authored for the user."""
  code = sqlstate(error)
  if code == "PGRST116":
    return {"code": "NOT_FOUND", "details": _NOT_FOUND_DETAILS}
  if code == "42501":
    return {"code": "DB_PERMISSION_DENIED", "details": _db_details(error)}
  if code == "23514":
    details = {**check_violation, "pg_code": code, "pg_message": db_message(error)} if check_violation else _db_details(error)
    return {"code": "VALIDATION_ERROR", "details": details}
  return {"code": "INTERNAL_ERROR", "details": _db_details(error)}


def is_benefit_period_ordered(valid_from: str | None, valid_to: str | None) -> bool:
  """Mirror of the table CHECK (valid_to IS NULL OR valid_to >= valid_from), inclusive."""
  return valid_from is None or valid_to is None or valid_to >= valid_from


def _with_bike_calculation(base: dict[str, Any], annual_market_value: Any) -> tuple[Any, dict[str, Any]]:
  calc = calculate_bike_benefit(annual_market_value)
  return calc["monthlyValue"], {
    **base,
    "annual_market_value": annual_market_value,
    "annual_taxable": calc["annualTaxable"],
    "tax_free_portion": calc["taxFreePortion"],
  }


def build_employee_benefit_insert(body: dict[str, Any], employee_id: str) -> dict[str, Any]:
  """The row a create would insert (pure: shared by the write and the dry-run)."""
  monthly_value = body.get("monthly_value")
  monthly_value = 0 if monthly_value is None else monthly_value
  metadata = body.get("metadata")
  metadata = {} if metadata is None else metadata
  if body.get("benefit_type") == "bike" and "annual_market_value" in body:
    monthly_value, metadata = _with_bike_calculation(metadata, body["annual_market_value"])
  return {
    "employee_id": employee_id,
    "benefit_type": body.get("benefit_type"),
    "description": body.get("description"),
    "monthly_value": monthly_value,
    "valid_from": body.get("valid_from"),
    "valid_to": body.get("valid_to"),
    "metadata": metadata,
    "is_active": True if body.get("is_active") is None else body["is_active"],
  }


async def list_employee_benefits(session: AsyncSession, *, company_id: Any, employee_id: str, active: bool | None = None) -> dict[str, Any]:
  emp = await _assert_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  sql = f"SELECT {BENEFIT_COLUMNS} FROM employee_benefits WHERE company_id = :c AND employee_id = CAST(:e AS uuid)"
  params: dict[str, Any] = {"c": company_id, "e": employee_id}
  if active is not None:
    sql += " AND is_active = :active"
    params["active"] = active
  result = await attempt(session, sql + " ORDER BY valid_from DESC, created_at DESC", params)
  if result.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(result.error)}
  return {"ok": True, "data": json_rows(result)}


async def create_employee_benefit(
  session: AsyncSession, *, company_id: Any, employee_id: str, user_id: Any, body: dict[str, Any], dry_run: bool = False
) -> dict[str, Any]:
  emp = await _assert_employee(session, company_id, employee_id)
  if not emp["ok"]:
    return emp
  preview = build_employee_benefit_insert(body, employee_id)
  if dry_run:
    return {"ok": True, "data": {"committed": False, "preview": preview}}
  invalidated = await invalidate_run_calculation(session, company_id, employee_id=employee_id)
  if invalidated is not None:
    return invalidated
  inserted = await insert_returning(
    session,
    "employee_benefits",
    {
      "employee_id": preview["employee_id"],
      "company_id": company_id,
      "user_id": user_id,
      "benefit_type": preview["benefit_type"],
      "description": preview["description"],
      "monthly_value": preview["monthly_value"],
      "valid_from": preview["valid_from"],
      "valid_to": preview["valid_to"],
      "metadata": preview["metadata"],
      "is_active": preview["is_active"],
    },
    returning=BENEFIT_COLUMNS,
  )
  if inserted.error is not None:
    return {"ok": False, **_map_write_error(inserted.error)}
  return {"ok": True, "data": {"committed": True, "row": json_rows(inserted)[0]}}


async def _fetch(session: AsyncSession, company_id: Any, employee_id: str, benefit_id: str) -> Any:
  return await attempt(
    session,
    f"SELECT {BENEFIT_COLUMNS} FROM employee_benefits WHERE id = CAST(CAST(:id AS text) AS uuid) "
    + "AND employee_id = CAST(CAST(:e AS text) AS uuid) AND company_id = :c",
    {"id": benefit_id, "e": employee_id, "c": company_id},
  )


_UPDATABLE = ("description", "monthly_value", "valid_from", "valid_to", "metadata", "is_active")


async def update_employee_benefit(
  session: AsyncSession, *, company_id: Any, employee_id: str, benefit_id: str, patch: dict[str, Any], dry_run: bool = False
) -> dict[str, Any]:
  # Scoped by employee and company: the ownership check as well.
  fetched = await _fetch(session, company_id, employee_id, benefit_id)
  if fetched.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(fetched.error)}
  if not fetched.rows:
    return {"ok": False, "code": "NOT_FOUND", "details": _NOT_FOUND_DETAILS}
  existing = json_rows(fetched)[0]

  # Validity period against the MERGED state.
  merged_from = patch.get("valid_from") if patch.get("valid_from") is not None else existing.get("valid_from")
  merged_to = patch["valid_to"] if "valid_to" in patch else existing.get("valid_to")
  if not is_benefit_period_ordered(merged_from, merged_to):
    return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "valid_to", "message": BENEFIT_PERIOD_ORDER_MESSAGE}}

  updates = {key: patch[key] for key in _UPDATABLE if key in patch}

  if "annual_market_value" in patch:
    if existing.get("benefit_type") != "bike":
      return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "annual_market_value", "message": ANNUAL_MARKET_VALUE_BIKE_ONLY_MESSAGE}}
    monthly_value, metadata = _with_bike_calculation({**(existing.get("metadata") or {}), **(patch.get("metadata") or {})}, patch["annual_market_value"])
    updates["monthly_value"] = monthly_value
    updates["metadata"] = metadata

  if dry_run:
    return {"ok": True, "data": {"committed": False, "preview": {**existing, **updates}}}
  # Nothing to change: answer with the stored row.
  if not updates:
    return {"ok": True, "data": {"committed": True, "row": existing}}

  invalidated = await invalidate_run_calculation(session, company_id, employee_id=employee_id)
  if invalidated is not None:
    return invalidated

  # supabase-js drops undefined keys: only the set ones are written, in the TS literal's order.
  ordered = {key: updates[key] for key in _UPDATABLE if key in updates}
  updated = await update_returning(
    session, "employee_benefits", ordered, {"id": benefit_id, "employee_id": employee_id, "company_id": company_id}, returning=BENEFIT_COLUMNS
  )
  if updated.error is not None:
    return {"ok": False, **_map_write_error(updated.error, {"field": "valid_to", "message": BENEFIT_PERIOD_ORDER_MESSAGE})}
  if not updated.rows:
    return {"ok": False, "code": "NOT_FOUND", "details": _NOT_FOUND_DETAILS}
  return {"ok": True, "data": {"committed": True, "row": json_rows(updated)[0]}}


async def delete_employee_benefit(session: AsyncSession, *, company_id: Any, employee_id: str, benefit_id: str, dry_run: bool = False) -> dict[str, Any]:
  filters = {"id": benefit_id, "employee_id": employee_id, "company_id": company_id}
  if dry_run:
    fetched = await _fetch(session, company_id, employee_id, benefit_id)
    if fetched.error is not None:
      return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(fetched.error)}
    if not fetched.rows:
      return {"ok": False, "code": "NOT_FOUND", "details": _NOT_FOUND_DETAILS}
    return {"ok": True, "data": {"committed": False, "preview": json_rows(fetched)[0]}}

  invalidated = await invalidate_run_calculation(session, company_id, employee_id=employee_id)
  if invalidated is not None:
    return invalidated

  async def keep_and_deactivate() -> dict[str, Any]:
    kept = await update_returning(session, "employee_benefits", {"is_active": False}, filters, returning="id")
    if kept.error is not None:
      return {"ok": False, **_map_write_error(kept.error)}
    return {"ok": True, "data": {"committed": True, "deleted": False, "deactivated": len(kept.rows) > 0}}

  # Pre-check, not the invariant (the NO ACTION foreign key is): saves a refused DELETE round trip.
  referencing = await attempt(
    session,
    "SELECT count(*) AS n FROM salary_line_items WHERE company_id = :c AND source_benefit_id = CAST(CAST(:b AS text) AS uuid)",
    {"c": company_id, "b": benefit_id},
  )
  if referencing.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": _db_details(referencing.error)}
  if int(referencing.rows[0]["n"]) > 0:
    return await keep_and_deactivate()

  deleted = await attempt(
    session,
    "DELETE FROM employee_benefits WHERE id = CAST(CAST(:id AS text) AS uuid) AND employee_id = CAST(CAST(:e AS text) AS uuid) "
    + "AND company_id = :c RETURNING id",
    {"id": benefit_id, "e": employee_id, "c": company_id},
  )
  # 23503: a recalculation derived a line between the count and this delete (#2801).
  if deleted.error is not None and sqlstate(deleted.error) == "23503":
    return await keep_and_deactivate()
  if deleted.error is not None:
    return {"ok": False, **_map_write_error(deleted.error)}
  return {"ok": True, "data": {"committed": True, "deleted": len(deleted.rows) > 0}}


# ── v1 wire shape ───────────────────────────────────────────────────────────────────────────────────────────────────


class EmployeeBenefitResourceSchema(ZodModel):
  employee_benefit_id: Annotated[ZString, uuid()]
  benefit_type: EmployeeBenefitTypeSchema
  description: ZString
  # Monthly taxable förmånsvärde in SEK, the amount the engine derives per run.
  monthly_value: ZMoney
  # Bike only: the annual market value the monthly value was derived from.
  annual_market_value: ZMoney | None
  valid_from: ZString
  valid_to: ZString | None
  is_active: ZBool
  metadata: dict[ZString, Any]
  created_at: ZString
  updated_at: ZString


def _stored_annual_market_value(metadata: dict[str, Any] | None) -> Any:
  value = (metadata or {}).get("annual_market_value")
  is_number = isinstance(value, int | float | Decimal) and not isinstance(value, bool)
  return value if is_number and math.isfinite(value) else None


def to_employee_benefit_preview_resource(preview: dict[str, Any]) -> dict[str, Any]:
  return {
    "benefit_type": preview["benefit_type"],
    "description": preview["description"],
    "monthly_value": preview["monthly_value"],
    "annual_market_value": _stored_annual_market_value(preview.get("metadata")),
    "valid_from": preview["valid_from"],
    "valid_to": preview["valid_to"],
    "is_active": preview["is_active"],
    "metadata": preview.get("metadata") or {},
  }


def to_employee_benefit_resource(row: dict[str, Any]) -> dict[str, Any]:
  return {
    "employee_benefit_id": row["id"],
    **to_employee_benefit_preview_resource(row),
    "created_at": row["created_at"],
    "updated_at": row["updated_at"],
  }
