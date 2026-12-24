"""Employee master-data commands: the one create and update every door runs (port of src/lib/salary/employee-commands.ts
at the f55bc8614 pin): the dashboard routes (api.salary.employee_endpoints), the v1 routes, and the MCP staging tools
(which run these in dry-run) with their commit executors. Each door parses its own request shape and phrases the
result; the rules live here, so a door cannot skip one.

PII contract: these functions never receive a plaintext personnummer. The door validates and seals it with
seal_personnummer; the service gets only the sealed pair, which is also all that pending_operations.params ever holds.
Every row a command returns is masked: no ciphertext, no last4, the display form under `personnummer_masked`.

Results are the TS EmployeeCommandResult objects as dicts: `{ok: True, data}` or `{ok: False, code, details?, cause?}`
(`cause`: the raw database error behind INTERNAL_ERROR, for the door to classify). `data` is the summary plus `row`, the
masked row in the caller's columns; an update adds `previous` (the stored row, same shape) and `changes` (the columns it
writes, empty for a no-op). Soft delete is api.salary.employee_soft_delete.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.api_schemas.salary import CreateEmployeeSchema, UpdateEmployeeSchema
from api.common.logger import create_logger
from api.companies.context import get_company_entity_type
from api.customers.personal_number_shape import REDACTED_PERSONNUMMER
from api.events.bus import event_bus
from api.events.types import EmployeeCreated, event
from api.salary.employee_update_rules import (
  EMPLOYEE_UPDATE_REQUEST_ONLY_KEYS,
  SAMMALONEREGELN_KOLLEKTIVAVTAL_KEY,
  EmployeeUpdateIssue,
  sammaloneregeln_degree_change,
  validate_employee_update,
)
from api.salary.employment_rules import EF_OWNER_EMPLOYMENT_ERROR, is_employment_type_allowed_for_entity
from api.salary.extra_tax import extra_tax_issue_from_db_error, validate_extra_tax
from api.salary.invalidate_calculation import changes_calculation_input, invalidate_run_calculation
from api.salary.jamkning_rules import jamkning_issue_from_db_error, validate_jamkning
from api.salary.payment.bank_account import validate_employee_bank_account
from api.salary.personnummer import decrypt_personnummer, encrypt_personnummer, extract_last4, mask_personnummer, validate_personnummer
from api.salary.rows import db_message, insert_returning, json_rows, select_rows, sqlstate, update_returning
from api.salary.run_employees import follow_employee_salary_in_draft_runs
from api.salary.sammaloneregeln_kollektivavtal_record import record_sammaloneregeln_kollektivavtal

log = create_logger("salary/employee-commands")


@dataclass(frozen=True, slots=True)
class SealedIdentity:
  """A personnummer as the service receives it: sealed for storage."""

  personnummer_encrypted: str
  personnummer_last4: str


_MASK_CHAR = re.compile(r"x", re.IGNORECASE)


def seal_personnummer(raw: Any) -> SealedIdentity | str:
  """Validate a plaintext personnummer and seal it for storage, or the Swedish message that refuses it: the one check
  every door runs. A masked display value is refused explicitly: validate_personnummer strips non-digits, so a decorated
  value carrying 12 real digits would otherwise pass. The message never echoes the input."""
  if not isinstance(raw, str) or raw.strip() == "":
    return "Personnummer kan inte tömmas. Utelämna fältet för att lämna det oförändrat."
  if _MASK_CHAR.search(raw):
    return "Maskerat personnummer kan inte sparas. Skicka hela personnummret (12 siffror) eller utelämna fältet."
  validation = validate_personnummer(raw)
  if not validation["valid"]:
    return validation.get("error") or "Ogiltigt personnummer"
  return SealedIdentity(encrypt_personnummer(raw), extract_last4(raw))


def _writable_columns(schema: Any) -> frozenset[str]:
  """Columns a command is allowed to write: the keys of the schema the doors validate with, per verb, so a key the
  tools advertise cannot be dropped at this last step (crm#1133). personnummer is never writable here, and neither is a
  request-only key such as the kollektivavtal confirmation."""
  return frozenset(key for key in schema.model_fields if key != "personnummer" and key not in EMPLOYEE_UPDATE_REQUEST_ONLY_KEYS)


EMPLOYEE_CREATE_COLUMNS = _writable_columns(CreateEmployeeSchema)
EMPLOYEE_UPDATE_COLUMNS = _writable_columns(UpdateEmployeeSchema)


def _pick_writable(fields: Mapping[str, Any], writable: frozenset[str]) -> dict[str, Any]:
  """An absent key leaves the column unchanged; None is kept, it clears the column (the update contract, #3008)."""
  return {key: value for key, value in fields.items() if key in writable}


def _mask_row(row: Mapping[str, Any]) -> dict[str, Any]:
  """mask_employee_for_response's shape, but never raising: a row whose ciphertext cannot be decrypted (a wrong key on a
  restored database) answers redacted rather than failing a write that already happened."""
  masked = REDACTED_PERSONNUMMER
  personnummer = row.get("personnummer")
  if isinstance(personnummer, str) and personnummer != "":
    try:
      masked = mask_personnummer(decrypt_personnummer(personnummer))
    except Exception as err:
      log.warning("employee personnummer could not be decrypted; answered redacted", error=type(err).__name__)
  return {**{k: v for k, v in row.items() if k not in ("personnummer", "personnummer_last4")}, "personnummer_masked": masked}


# What every answer needs, whatever columns the caller asked for.
_SUMMARY_COLUMNS = ("id", "first_name", "last_name", "personnummer", "is_active")


def _column_list(columns: str) -> list[str]:
  return [c for c in (part.strip() for part in columns.split(",")) if c]


def _select_columns(columns: str | None) -> str:
  if not columns or columns == "*":
    return "*"
  return ", ".join(dict.fromkeys([*_SUMMARY_COLUMNS, *_column_list(columns)]))


def _project(masked: dict[str, Any], columns: str | None) -> dict[str, Any]:
  """A masked row in the caller's columns: a row read with '*' (a dry run, a no-op) gets the shape a write would have
  read back. personnummer stands for its masked form."""
  if not columns or columns == "*":
    return masked
  return {("personnummer_masked" if c == "personnummer" else c): masked.get("personnummer_masked" if c == "personnummer" else c) for c in _column_list(columns)}


def _summary(masked: Mapping[str, Any], employee_id: str | None) -> dict[str, Any]:
  return {
    "employee_id": employee_id,
    "first_name": masked.get("first_name"),
    "last_name": masked.get("last_name"),
    "personnummer_masked": masked["personnummer_masked"],
    "is_active": masked.get("is_active"),
  }


def _validation_error(details: dict[str, Any]) -> dict[str, Any]:
  return {"ok": False, "code": "VALIDATION_ERROR", "details": details}


def _internal(error: Any) -> dict[str, Any]:
  return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(error)}, "cause": error}


def _issues_refusal(found: Iterable[Any]) -> dict[str, Any]:
  """VALIDATION_ERROR, or the issues' own registered code when every issue carries the same one (the sammalöneregeln
  rule), so a door can phrase it."""
  issues: Sequence[Any] = list(found)
  codes = {getattr(i, "code", None) for i in issues}
  code = codes.pop() if len(codes) == 1 else None
  return {
    "ok": False,
    "code": code or "VALIDATION_ERROR",
    "details": {
      "field": issues[0].field,
      "message": ". ".join(i.message for i in issues),
      "issues": [{"field": i.field, "message": i.message} for i in issues],
    },
  }


async def _employment_type_refusal(session: AsyncSession, company_id: Any, employment_type: Any) -> dict[str, Any] | None:
  """EF owners cannot be on payroll (egna uttag, not lön). The DB trigger is the all-paths backstop. #782"""
  entity_type = await get_company_entity_type(session, company_id)
  if is_employment_type_allowed_for_entity(entity_type, employment_type):
    return None
  return _issues_refusal([EmployeeUpdateIssue("employment_type", EF_OWNER_EMPLOYMENT_ERROR)])


async def create_employee(
  session: AsyncSession, *, company_id: Any, user_id: Any, staged: dict[str, Any], dry_run: bool = False, columns: str | None = None
) -> dict[str, Any]:
  """`staged` (the TS's `input`) is the validated CreateEmployeeSchema fields with the personnummer replaced by the
  sealed pair (seal_personnummer). `dry_run` validates and answers the would-be row without inserting. `columns`: the
  employees columns for `row` ('*' by default)."""
  rest = dict(staged)
  personnummer_encrypted = rest.pop("personnummer_encrypted", None)
  personnummer_last4 = rest.pop("personnummer_last4", None)
  if not personnummer_encrypted or not personnummer_last4:
    return _validation_error({"field": "personnummer_encrypted"})

  fields = _pick_writable(rest, EMPLOYEE_CREATE_COLUMNS)
  if not fields.get("first_name") or not fields.get("last_name") or not fields.get("employment_start"):
    return _validation_error({"message": "first_name, last_name and employment_start are required"})

  employment_type = fields.get("employment_type")
  employment_type = "employee" if employment_type is None else employment_type
  refusal = await _employment_type_refusal(session, company_id, employment_type)
  if refusal is not None:
    return refusal

  # The doors already ran CreateEmployeeSchema, but this is the last gate before the row exists: an incomplete beslut
  # must never be stored, since the engine silently ignores it (#2058).
  for issues in (
    validate_employee_bank_account(fields.get("clearing_number"), fields.get("bank_account_number")),
    validate_jamkning(fields),
    validate_extra_tax(fields),
  ):
    if issues:
      return _issues_refusal(issues)

  insert = {
    "company_id": company_id,
    "user_id": user_id,
    "personnummer": personnummer_encrypted,
    "personnummer_last4": personnummer_last4,
    "employment_type": employment_type,
    **fields,
  }
  if dry_run:
    masked = _mask_row({"id": None, "is_active": True, "created_at": None, **insert})
    return {"ok": True, "data": {**_summary(masked, None), "row": _project(masked, columns)}}

  inserted = await insert_returning(session, "employees", insert, returning=_select_columns(columns))
  if inserted.error is not None:
    # The TS narrowed on the error's `constraint`, which supabase-js' PostgrestError never carried: every unique
    # violation answered the duplicate-personnummer code.
    if sqlstate(inserted.error) == "23505":
      return {"ok": False, "code": "EMPLOYEE_DUPLICATE_PERSONNUMMER", "details": {"field": "personnummer"}}
    return _internal(inserted.error)

  masked = _mask_row(json_rows(inserted)[0])
  # Every door creates through here, so the event names every new employee once: ids only, never the person's details.
  # The employee exists; an event that could not be sent changes nothing for it.
  try:
    await event_bus.emit(event(EmployeeCreated(employee_id=masked["id"], user_id=str(user_id), company_id=str(company_id))), session=session)
  except Exception as err:
    log.warning("employee.created could not be emitted", error=repr(err))
  return {"ok": True, "data": {**_summary(masked, masked["id"]), "row": _project(masked, columns)}}


async def update_employee(
  session: AsyncSession,
  *,
  company_id: Any,
  employee_id: str,
  patch: dict[str, Any],
  identity: SealedIdentity | None = None,
  dry_run: bool = False,
  columns: str | None = None,
  user_id: Any = None,
) -> dict[str, Any]:
  """`patch` is the validated UpdateEmployeeSchema fields; a personnummer is never accepted there, identity changes go
  through `identity` (sealed by the dashboard door; v1 and MCP keep identity immutable). `dry_run` validates the merged
  row and answers it without writing. `user_id`: who the change is attributed to in audit_log (a kollektivavtal
  confirmation is recorded there)."""
  if "personnummer" in patch or "personnummer_encrypted" in patch:
    return _validation_error({"field": "personnummer", "message": "Identity is immutable post-create."})

  updates = _pick_writable(patch, EMPLOYEE_UPDATE_COLUMNS)

  found = await select_rows(session, "employees", {"id": employee_id, "company_id": company_id})
  if found.error is not None:
    return _internal(found.error)
  if not found.rows:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  stored = json_rows(found)[0]
  previous = _project(_mask_row(stored), columns)

  # Merged-state validation (#3008). The kollektivavtal confirmation is a request key, not a column, so it is read off
  # the patch itself.
  confirmed = patch.get(SAMMALONEREGELN_KOLLEKTIVAVTAL_KEY) is True
  issues = validate_employee_update(stored, updates, sammaloneregeln_kollektivavtal=confirmed)
  if issues:
    return _issues_refusal(issues)
  # Set only when the confirmation is what lets this update through.
  kept_by_kollektivavtal = sammaloneregeln_degree_change(stored, updates) if confirmed else None

  if "employment_type" in updates:
    # Only when the caller changes it, like the enforce_ef_no_owner_employee trigger (UPDATE OF employment_type).
    refusal = await _employment_type_refusal(session, company_id, updates["employment_type"])
    if refusal is not None:
      return refusal

  writes = dict(updates)
  if identity is not None:
    writes["personnummer"] = identity.personnummer_encrypted
    writes["personnummer_last4"] = identity.personnummer_last4
  merged = {**stored, **writes}

  # Nothing to change, or a dry run: the row as it is or would be, unwritten.
  if dry_run or not writes:
    masked = _mask_row(merged)
    return {"ok": True, "data": {**_summary(masked, employee_id), "row": _project(masked, columns), "previous": previous, "changes": updates}}

  if changes_calculation_input(stored, writes):
    invalidated = await invalidate_run_calculation(session, company_id, employee_id=employee_id)
    if invalidated is not None:
      return invalidated

  updated = await update_returning(session, "employees", writes, {"id": employee_id, "company_id": company_id}, returning=_select_columns(columns))
  if updated.error is not None:
    if sqlstate(updated.error) == "23505":
      return {"ok": False, "code": "EMPLOYEE_DUPLICATE_PERSONNUMMER", "details": {"field": "personnummer"}}
    # A CHECK constraint refused the row: the merged-state check above passed against a snapshot another request has
    # since changed, or this is a legacy incomplete beslut (stored before #2240) whose next edit must complete or clear it
    # (#2256). Same VALIDATION_ERROR and sentence as that check, derived from the merged row.
    issue = jamkning_issue_from_db_error(updated.error, merged) or extra_tax_issue_from_db_error(updated.error)
    return _issues_refusal([issue]) if issue is not None else _internal(updated.error)
  if len(updated.rows) != 1:
    # `.single()` on no row: PGRST116, which get_error_message maps like any other failure.
    message = "JSON object requested, multiple (or no) rows returned"
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": message}, "cause": {"code": "PGRST116", "message": message}}

  # Semesterlagen 16 § andra stycket 3-4 would have moved this employee to procentregeln; the caller confirmed a central
  # kollektivavtal (2 a §). Record who said so, never failing the saved update.
  if kept_by_kollektivavtal is not None:
    await record_sammaloneregeln_kollektivavtal(
      session,
      company_id=company_id,
      employee_id=employee_id,
      user_id=user_id,
      employment_degree_from=kept_by_kollektivavtal[0],
      employment_degree_to=kept_by_kollektivavtal[1],
    )

  # A corrected monthly salary reaches the draft runs that still start from the old one (crm#1337). The employee is
  # saved whatever happens here: a run that could not follow keeps its figure.
  if "monthly_salary" in updates or "salary_type" in updates:
    await follow_employee_salary_in_draft_runs(session, company_id=company_id, employee_id=employee_id, previous=stored, current=merged)

  masked = _mask_row(json_rows(updated)[0])
  return {"ok": True, "data": {**_summary(masked, employee_id), "row": _project(masked, columns), "previous": previous, "changes": updates}}
