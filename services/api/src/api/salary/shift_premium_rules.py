"""Shift premium rules (OB-tillägg / övertid): the CRUD service behind the dashboard routes, the v1 REST mirror and the
settings panel (port of src/lib/salary/shift-premium-rules.ts, ported early by salary.api.11).

The table (shift_premium_rules) feeds api.salary.shift_premium_engine inside every salary calculation. This module is
the one write path, so both API surfaces share the same checks:

  - every named employee must belong to the company (an id from another tenant would be silently ignored by the engine
    and the rule would look configured while paying nobody);
  - a monthly_divisor rule never names an hourly-paid employee: the form divides the månadslön, which an hourly-paid
    employee does not have, so the engine would pass them over;
  - the scope pair (all employees XOR named employees), the amount field of the form and the validity order hold on the
    MERGED state of an update, where the stored row supplies what the patch leaves out.

Deleting a rule that a payslip line derives from is refused by the schema (salary_line_items.source_premium_rule_id is a
NO ACTION foreign key), so such a rule is switched off instead and the line keeps its source. Ending a rule on a date
(valid_to) is the normal way to stop it.

Time values travel as 'HH:MM'. Postgres stores TIME as 'HH:MM:SS', so reads normalise back to 'HH:MM' and both surfaces
agree on one shape. Results are `{"ok": True, "data"}` or `{"ok": False, "code", "details"?}`.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.api_schemas.salary import (
  SHIFT_PREMIUM_VALIDITY_MESSAGE,
  shift_premium_amount_field_error,
  shift_premium_amount_message,
  shift_premium_scope_is_consistent,
)
from api.salary.invalidate_calculation import invalidate_run_calculation
from api.salary.rows import attempt, db_message, insert_returning, json_rows, select_rows, sqlstate, update_returning

_TABLE = "shift_premium_rules"
_COLUMNS = (
  "id, company_id, name, applies_to_all_employees, applies_to_employee_ids, day_of_week, start_time, end_time, amount_form, premium_percent, "
  + "monthly_divisor, sek_per_hour, hourly_divisor, valid_from, valid_to, item_type, priority, is_active, created_at, updated_at, created_by"
)
_AMOUNT_FIELDS = ("premium_percent", "monthly_divisor", "sek_per_hour", "hourly_divisor")


def _ok(data: Any) -> dict[str, Any]:
  return {"ok": True, "data": data}


def _fail(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  return {"ok": False, "code": code} if details is None else {"ok": False, "code": code, "details": details}


def _internal(error: Any) -> dict[str, Any]:
  return _fail("INTERNAL_ERROR", {"message": db_message(error)})


def to_clock_time(value: str) -> str:
  """'HH:MM:SS' (Postgres TIME) to 'HH:MM'. Already-short values pass through."""
  return value[:5]


def _normalise_row(row: dict[str, Any]) -> dict[str, Any]:
  return {
    **row,
    "start_time": to_clock_time(row["start_time"]),
    "end_time": to_clock_time(row["end_time"]),
    "day_of_week": sorted(row["day_of_week"] or []),
    "applies_to_employee_ids": row["applies_to_employee_ids"] or [],
  }


async def list_shift_premium_rules(session: AsyncSession, *, company_id: Any, include_inactive: bool = False) -> dict[str, Any]:
  """The company's rules, the active ones (the set the salary engine loads) unless `include_inactive`."""
  filters: dict[str, Any] = {"company_id": company_id}
  if not include_inactive:
    filters["is_active"] = "true"
  read = await select_rows(session, _TABLE, filters, columns=_COLUMNS, order="priority DESC, name, valid_from NULLS FIRST")
  if read.error is not None:
    return _internal(read.error)
  return _ok([_normalise_row(r) for r in json_rows(read)])


async def get_shift_premium_rule(session: AsyncSession, *, company_id: Any, rule_id: str) -> dict[str, Any]:
  read = await select_rows(session, _TABLE, {"company_id": company_id, "id": rule_id}, columns=_COLUMNS)
  if read.error is not None:
    return _internal(read.error)
  rows = json_rows(read)
  return _ok(_normalise_row(rows[0])) if rows else _fail("SHIFT_PREMIUM_RULE_NOT_FOUND")


async def check_named_employees(session: AsyncSession, company_id: Any, employee_ids: Sequence[str]) -> dict[str, Any]:
  """The named employees as the company holds them: the ids it does not own (`foreign`), and the owned ones that are
  hourly-paid (`hourly`, outside a monthly_divisor rule)."""
  if not employee_ids:
    return _ok({"foreign": [], "hourly": []})
  read = await attempt(
    session,
    "SELECT id, salary_type FROM employees WHERE company_id = :c AND id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))",
    {"c": company_id, "ids": list(employee_ids)},
  )
  if read.error is not None:
    return _internal(read.error)
  rows = json_rows(read)
  known = {r["id"] for r in rows}
  return _ok({"foreign": [i for i in employee_ids if i not in known], "hourly": [r["id"] for r in rows if r["salary_type"] == "hourly"]})


async def verify_named_employees(session: AsyncSession, *, company_id: Any, amount_form: str, employee_ids: Sequence[str]) -> dict[str, Any]:
  """The checks every write runs on the rule it would leave behind: named employees exist in the company, and a
  monthly_divisor rule names no hourly-paid employee. Shared with the dry runs of the v1 routes."""
  checked = await check_named_employees(session, company_id, employee_ids)
  if not checked["ok"]:
    return checked
  if checked["data"]["foreign"]:
    return _fail("SHIFT_PREMIUM_RULE_EMPLOYEE_NOT_FOUND", {"missing_employee_ids": checked["data"]["foreign"]})
  if amount_form == "monthly_divisor" and checked["data"]["hourly"]:
    return _fail("SHIFT_PREMIUM_RULE_HOURLY_EMPLOYEE", {"hourly_employee_ids": checked["data"]["hourly"]})
  return _ok(None)


def _write_error(error: Any) -> dict[str, Any]:
  # 23514: a CHECK the schemas mirror (amount fields, validity, bounds).
  return _fail("VALIDATION_ERROR" if sqlstate(error) == "23514" else "INTERNAL_ERROR", {"message": db_message(error)})


async def create_shift_premium_rule(session: AsyncSession, *, company_id: Any, user_id: Any, input_: Mapping[str, Any]) -> dict[str, Any]:
  """`input_`: CreateShiftPremiumRuleSchema's output."""
  employees_ok = await verify_named_employees(session, company_id=company_id, amount_form=input_["amount_form"], employee_ids=input_["applies_to_employee_ids"])
  if not employees_ok["ok"]:
    return employees_ok

  invalidated = await invalidate_run_calculation(session, company_id, every_run=True)
  if invalidated is not None:
    return invalidated

  created = await insert_returning(
    session,
    _TABLE,
    {
      "company_id": str(company_id),
      "created_by": str(user_id),
      "name": input_["name"],
      "day_of_week": sorted(input_["day_of_week"]),
      "start_time": input_["start_time"],
      "end_time": input_["end_time"],
      "amount_form": input_["amount_form"],
      **{field: input_.get(field) for field in _AMOUNT_FIELDS},
      "valid_from": input_["valid_from"],
      "valid_to": input_.get("valid_to"),
      "item_type": input_["item_type"],
      "priority": input_["priority"],
      "applies_to_all_employees": input_["applies_to_all_employees"],
      "applies_to_employee_ids": input_["applies_to_employee_ids"],
      "is_active": input_["is_active"],
    },
    returning=_COLUMNS,
  )
  if created.error is not None:
    return _write_error(created.error)
  return _ok(_normalise_row(json_rows(created)[0]))


def _merge_amount_fields(existing: Mapping[str, Any], input_: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
  """The amount form and fields an update writes. Sending amount_form switches the form: the fields of the other forms
  are cleared, so the caller names only the new form's field. Without amount_form the stored form stays and the patch may
  only touch its own field (and hourly_divisor on a percent rule)."""
  form = input_.get("amount_form") or existing["amount_form"]
  stored: Mapping[str, Any] = existing if form == existing["amount_form"] else {}
  fields = {field: input_[field] if input_.get(field) is not None else stored.get(field) for field in _AMOUNT_FIELDS}
  if "hourly_divisor" in input_:
    fields["hourly_divisor"] = input_["hourly_divisor"]
  return form, fields


async def merge_shift_premium_rule_update(session: AsyncSession, *, company_id: Any, existing: Mapping[str, Any], input_: Mapping[str, Any]) -> dict[str, Any]:
  """The rule an update would leave behind, with every merged-state check applied: `{rule, patch}`, the rule and the
  columns the update writes. `input_` holds only the keys the caller sent. Reads nothing but the named employees; the v1
  dry run answers with `rule`, the update writes `patch`."""

  # Scope is validated on the MERGED state: a patch that only flips applies_to_all_employees to false must not leave the
  # stored empty list behind (a rule that applies to nobody but reads as configured).
  merged_all = input_.get("applies_to_all_employees", existing["applies_to_all_employees"])
  merged_ids = input_.get("applies_to_employee_ids", existing["applies_to_employee_ids"])
  if not shift_premium_scope_is_consistent(merged_all, merged_ids):
    return _fail("SHIFT_PREMIUM_RULE_SCOPE_INVALID")

  form, fields = _merge_amount_fields(existing, input_)
  amount_error = shift_premium_amount_field_error(form, fields)
  if amount_error:
    return _fail("SHIFT_PREMIUM_RULE_FORM_INVALID", {"field": amount_error, "message": shift_premium_amount_message(amount_error)})

  merged_from = input_.get("valid_from", existing["valid_from"])
  merged_to = input_.get("valid_to", existing["valid_to"])
  if merged_from and merged_to and merged_to < merged_from:
    return _fail("SHIFT_PREMIUM_RULE_VALIDITY_INVALID", {"field": "valid_to", "message": SHIFT_PREMIUM_VALIDITY_MESSAGE})

  # Re-verify the named employees whenever the list or the form changes: switching a rule to monthly_divisor must not
  # keep an hourly-paid name.
  if "applies_to_employee_ids" in input_ or form != existing["amount_form"]:
    employees_ok = await verify_named_employees(session, company_id=company_id, amount_form=form, employee_ids=[] if merged_all else merged_ids)
    if not employees_ok["ok"]:
      return employees_ok

  patch = dict(input_)
  if "day_of_week" in patch:
    patch["day_of_week"] = sorted(patch["day_of_week"])
  if any(key in input_ for key in ("amount_form", *_AMOUNT_FIELDS)):
    patch |= {"amount_form": form, **fields}
  return _ok({"rule": {**existing, **patch}, "patch": patch})


async def update_shift_premium_rule(session: AsyncSession, *, company_id: Any, rule_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  existing = await get_shift_premium_rule(session, company_id=company_id, rule_id=rule_id)
  if not existing["ok"]:
    return existing

  merged = await merge_shift_premium_rule_update(session, company_id=company_id, existing=existing["data"], input_=input_)
  if not merged["ok"]:
    return merged

  invalidated = await invalidate_run_calculation(session, company_id, every_run=True)
  if invalidated is not None:
    return invalidated

  updated = await update_returning(session, _TABLE, merged["data"]["patch"], {"company_id": company_id, "id": rule_id}, returning=_COLUMNS)
  if updated.error is not None:
    return _write_error(updated.error)
  rows = json_rows(updated)
  return _ok(_normalise_row(rows[0])) if rows else _fail("SHIFT_PREMIUM_RULE_NOT_FOUND")


async def delete_shift_premium_rule(session: AsyncSession, *, company_id: Any, rule_id: str) -> dict[str, Any]:
  """Remove a rule: `{id, deleted, deactivated}`. Rules are configuration, so a rule nothing derives from is
  hard-deleted. A rule a payslip line already derives from (draft or booked) is kept and switched off: the NO ACTION key
  on salary_line_items.source_premium_rule_id refuses the delete (23503), and the line keeps the rule it was paid under.
  A switched-off rule derives nothing on the next calculation. Deleting an unknown id is reported, not swallowed."""
  invalidated = await invalidate_run_calculation(session, company_id, every_run=True)
  if invalidated is not None:
    return invalidated

  deleted = await attempt(
    session, f"DELETE FROM {_TABLE} WHERE company_id = :c AND id = CAST(CAST(:id AS text) AS uuid) RETURNING id", {"c": company_id, "id": rule_id}
  )
  if deleted.error is not None and sqlstate(deleted.error) == "23503":
    off = await update_returning(session, _TABLE, {"is_active": False}, {"company_id": company_id, "id": rule_id}, returning="id")
    if off.error is not None:
      return _internal(off.error)
    return _ok({"id": rule_id, "deleted": False, "deactivated": True}) if off.rows else _fail("SHIFT_PREMIUM_RULE_NOT_FOUND")
  if deleted.error is not None:
    return _internal(deleted.error)
  return _ok({"id": rule_id, "deleted": True, "deactivated": False}) if deleted.rows else _fail("SHIFT_PREMIUM_RULE_NOT_FOUND")
