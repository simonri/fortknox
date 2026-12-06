"""Employee register routes (ports of src/app/api/salary/employees/**, salary.api.01):

GET    /salary/employees                     the roster (active only unless ?active=false), personnummer masked
POST   /salary/employees                     create an employee (personnummer validated and encrypted)
GET    /salary/employees/{id}                one employee, masked
PATCH  /salary/employees/{id}                sparse update with the merged-state rules (#3008)
DELETE /salary/employees/{id}                soft delete (is_active = false, BFL 7 kap retention)
GET    /salary/payroll-config/{year}         the year's statutory payroll figures
GET    /salary/employees/{id}/absence        absence days in a range
POST   /salary/employees/{id}/absence        upsert one absence day
DELETE /salary/employees/{id}/absence        delete one (date, type) row or a date range
"""

import re
from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.responses import Response

from api.common.api_schemas.salary import AbsenceRangeQuerySchema, AbsenceTypeSchema, CreateEmployeeSchema, UpdateEmployeeSchema, UpsertAbsenceDaySchema
from api.common.error_messages import get_error_message
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel, ZString, regex, zod_output
from api.companies.context import get_company_entity_type
from api.salary import absence
from api.salary.employee_update_rules import validate_employee_update
from api.salary.employment_rules import EF_OWNER_EMPLOYMENT_ERROR, is_employment_type_allowed_for_entity
from api.salary.jamkning_rules import jamkning_issue_from_db_error
from api.salary.payroll_config import load_payroll_config
from api.salary.personnummer import encrypt_personnummer, extract_last4, mask_employee_for_response, mask_personnummer, validate_personnummer
from api.salary.router import router
from api.salary.rows import attempt, insert_returning, json_rows, select_rows, sqlstate, update_returning

EMPLOYEE_NOT_FOUND = "Anställd hittades inte"
DUPLICATE_PERSONNUMMER = "En anställd med detta personnummer finns redan"


def _error(message: Any, status: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status)


@router.get("/salary/employees", summary="List employees", response_model=None)
@with_route_context("salary.employees.list")
async def list_employees(request: Request, ctx: RouteContext) -> Response:
  active_only = request.query_params.get("active") != "false"
  sql = "SELECT * FROM employees WHERE company_id = :c"
  if active_only:
    sql += " AND is_active = true"
  result = await attempt(ctx.session, sql + " ORDER BY last_name", {"c": ctx.company_id})
  if result.error is not None:
    return _error(get_error_message(result.error), 500)
  return JSONResponse({"data": [mask_employee_for_response(emp) for emp in json_rows(result)]})


def _or_null(body: dict[str, Any], key: str) -> Any:
  """`body.x || null`."""
  return body.get(key) or None


def _nullish(body: dict[str, Any], key: str, fallback: Any = None) -> Any:
  """`body.x ?? fallback`."""
  value = body.get(key)
  return fallback if value is None else value


@router.post("/salary/employees", summary="Create an employee", response_model=None)
@with_route_context("salary.employees.create", require_write=True)
async def create_employee(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateEmployeeSchema, log=ctx.log, operation="salary.employees.create"))
  except ValidationFailed as failed:
    return failed.response

  pnr_validation = validate_personnummer(body["personnummer"])
  if not pnr_validation["valid"]:
    return _error(pnr_validation["error"], 400)

  # An enskild firma owner cannot be put on payroll (#782); the trigger enforce_ef_no_owner_employee is the backstop.
  entity_type = await get_company_entity_type(ctx.session, ctx.company_id)
  if not is_employment_type_allowed_for_entity(entity_type, body.get("employment_type")):
    return _error(EF_OWNER_EMPLOYMENT_ERROR, 400)

  values = {
    "company_id": ctx.company_id,
    "user_id": ctx.user.id,
    "first_name": body.get("first_name"),
    "last_name": body.get("last_name"),
    "personnummer": encrypt_personnummer(body["personnummer"]),
    "personnummer_last4": extract_last4(body["personnummer"]),
    "employment_type": body.get("employment_type"),
    "employment_start": body.get("employment_start"),
    "employment_end": _or_null(body, "employment_end"),
    "employment_degree": body.get("employment_degree"),
    "hours_per_week": body.get("hours_per_week"),
    "workdays_per_week": body.get("workdays_per_week"),
    "salary_type": body.get("salary_type"),
    "monthly_salary": _or_null(body, "monthly_salary"),
    "hourly_rate": _or_null(body, "hourly_rate"),
    "tax_table_number": _or_null(body, "tax_table_number"),
    "tax_column": body.get("tax_column"),
    "tax_municipality": _or_null(body, "tax_municipality"),
    "is_sidoinkomst": body.get("is_sidoinkomst"),
    "f_skatt_status": body.get("f_skatt_status"),
    "clearing_number": _or_null(body, "clearing_number"),
    "bank_account_number": _or_null(body, "bank_account_number"),
    "vacation_rule": body.get("vacation_rule"),
    "vacation_days_per_year": body.get("vacation_days_per_year"),
    "semestertillagg_rate": body.get("semestertillagg_rate"),
    "vacation_pay_rate": _nullish(body, "vacation_pay_rate"),
    "email": _or_null(body, "email"),
    "phone": _or_null(body, "phone"),
    "address_line1": _or_null(body, "address_line1"),
    "postal_code": _or_null(body, "postal_code"),
    "city": _or_null(body, "city"),
    "vaxa_stod_eligible": body.get("vaxa_stod_eligible"),
    "vaxa_stod_start": _or_null(body, "vaxa_stod_start"),
    "vaxa_stod_end": _or_null(body, "vaxa_stod_end"),
    "jamkning_percentage": _nullish(body, "jamkning_percentage"),
    "jamkning_valid_from": _nullish(body, "jamkning_valid_from"),
    "jamkning_valid_to": _nullish(body, "jamkning_valid_to"),
    # Dimensions PR8: bag for the employee's P&L cost lines at booking.
    "default_dimensions": _nullish(body, "default_dimensions", {}),
  }
  # supabase-js drops undefined keys from the body: an absent schema key is not sent (the column default applies).
  values = {k: v for k, v in values.items() if k in _ALWAYS_SENT or k in body or v is not None}
  inserted = await insert_returning(ctx.session, "employees", values)
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      return _error(DUPLICATE_PERSONNUMMER, 409)
    return _error(get_error_message(inserted.error), 500)

  # The create response carries the mask under `personnummer_masked` only: never the ciphertext, never last4.
  created = {k: v for k, v in json_rows(inserted)[0].items() if k not in ("personnummer", "personnummer_last4")}
  return JSONResponse({"data": {**created, "personnummer_masked": mask_personnummer(body["personnummer"])}}, status_code=201)


# Keys whose value the TS always set (a `|| null` / `?? null` / `?? {}` or a required field), so they are sent even
# when the body left them out.
_ALWAYS_SENT = frozenset(
  {
    "company_id",
    "user_id",
    "personnummer",
    "personnummer_last4",
    "employment_end",
    "monthly_salary",
    "hourly_rate",
    "tax_table_number",
    "tax_municipality",
    "clearing_number",
    "bank_account_number",
    "vacation_pay_rate",
    "email",
    "phone",
    "address_line1",
    "postal_code",
    "city",
    "vaxa_stod_start",
    "vaxa_stod_end",
    "jamkning_percentage",
    "jamkning_valid_from",
    "jamkning_valid_to",
    "default_dimensions",
  }
)


def _write_error_response(error: Any, merged: dict[str, Any]) -> JSONResponse:
  """A refused UPDATE of an employee row (shared by PATCH and DELETE, #2697): 409 for a duplicate personnummer, 400
  with the validator's sentence for employees_jamkning_dates_check (#2256), else 500 with the user-facing text."""
  if sqlstate(error) == "23505":
    return _error(DUPLICATE_PERSONNUMMER, 409)
  issue = jamkning_issue_from_db_error(error, merged)
  if issue is not None:
    return _error(issue.message, 400)
  return _error(get_error_message(error), 500)


@router.get("/salary/employees/{employee_id}", summary="Get one employee", response_model=None)
@with_route_context("salary.employees.get")
async def get_employee(ctx: RouteContext, employee_id: str) -> Response:
  found = await select_rows(ctx.session, "employees", {"id": employee_id, "company_id": ctx.company_id})
  if found.error is not None or len(found.rows) != 1:
    return _error(EMPLOYEE_NOT_FOUND, 404)
  return JSONResponse({"data": mask_employee_for_response(json_rows(found)[0])})


_MASK_CHAR = re.compile(r"x", re.IGNORECASE)


@router.patch("/salary/employees/{employee_id}", summary="Update an employee", response_model=None)
@with_route_context("salary.employees.update", require_write=True)
async def update_employee(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, UpdateEmployeeSchema, log=ctx.log, operation="salary.employees.update"))
  except ValidationFailed as failed:
    return failed.response

  found = await select_rows(ctx.session, "employees", {"id": employee_id, "company_id": ctx.company_id})
  if found.error is not None or len(found.rows) != 1:
    return _error(EMPLOYEE_NOT_FOUND, 404)
  existing = json_rows(found)[0]

  # Merged-state rules on the row as it would be stored (#3008).
  merged = {**existing, **body}
  merged_errors = validate_employee_update(existing, body)
  if merged_errors:
    return _error(". ".join(i.message for i in merged_errors), 400)

  # Only when the caller changes employment_type: the EF owner/board rule (#782).
  if "employment_type" in body:
    entity_type = await get_company_entity_type(ctx.session, ctx.company_id)
    if not is_employment_type_allowed_for_entity(entity_type, body["employment_type"]):
      return _error(EF_OWNER_EMPLOYMENT_ERROR, 400)

  # personnummer is handled explicitly, never spread: absent leaves the identity alone; '' / null is refused (the
  # column is NOT NULL and AGI/KU need it); a masked value is refused; 12 digits are validated and re-encrypted.
  updates: dict[str, Any] = {k: v for k, v in body.items() if k != "personnummer"}
  if "personnummer" in body:
    raw_pnr = body["personnummer"]
    if not isinstance(raw_pnr, str) or raw_pnr.strip() == "":
      return _error("Personnummer kan inte tömmas. Utelämna fältet för att lämna det oförändrat.", 400)
    if _MASK_CHAR.search(raw_pnr):
      return _error("Maskerat personnummer kan inte sparas. Skicka hela personnummret (12 siffror) eller utelämna fältet.", 400)
    pnr_validation = validate_personnummer(raw_pnr)
    if not pnr_validation["valid"]:
      return _error(pnr_validation["error"], 400)
    updates["personnummer"] = encrypt_personnummer(raw_pnr)
    updates["personnummer_last4"] = extract_last4(raw_pnr)

  updated = await update_returning(ctx.session, "employees", updates, {"id": employee_id, "company_id": ctx.company_id})
  if updated.error is not None:
    return _write_error_response(updated.error, merged)
  if len(updated.rows) != 1:
    # .single() on no row: PGRST116, which getErrorMessage maps like any other failure.
    return _error(get_error_message({"code": "PGRST116", "message": "JSON object requested, multiple (or no) rows returned"}), 500)
  return JSONResponse({"data": mask_employee_for_response(json_rows(updated)[0])})


@router.delete("/salary/employees/{employee_id}", summary="Deactivate an employee", response_model=None)
@with_route_context("salary.employees.delete", require_write=True)
async def delete_employee(ctx: RouteContext, employee_id: str) -> Response:
  # Read before write: "not found" is decided here and only here (#2697). The jämkning columns come along because a
  # legacy incomplete row is refused by employees_jamkning_dates_check on any update, this one included.
  found = await select_rows(
    ctx.session,
    "employees",
    {"id": employee_id, "company_id": ctx.company_id},
    columns="id, jamkning_percentage, jamkning_valid_from, jamkning_valid_to",
  )
  if found.error is not None or len(found.rows) != 1:
    return _error(EMPLOYEE_NOT_FOUND, 404)
  existing = json_rows(found)[0]

  # Soft delete only, BFL 7 kap retention
  updated = await update_returning(ctx.session, "employees", {"is_active": False}, {"id": employee_id, "company_id": ctx.company_id}, returning="id")
  if updated.error is not None:
    return _write_error_response(updated.error, existing)
  if len(updated.rows) != 1:
    # .single() on no row: PGRST116 comes back as the error, so the TS's `if (!data)` 404 is unreachable.
    return _write_error_response({"code": "PGRST116", "message": "JSON object requested, multiple (or no) rows returned"}, existing)
  return JSONResponse({"data": {"id": str(updated.rows[0]["id"]), "is_active": False}})


# ── payroll config ──────────────────────────────────────────────────────────────────────────────────────────────────

_LEADING_INT = re.compile(r"\s*([+-]?[0-9]+)")


@router.get("/salary/payroll-config/{year}", summary="The year's payroll figures", response_model=None)
@with_route_context("salary.payroll_config.get")
async def get_payroll_config(ctx: RouteContext, year: str) -> Response:
  # parseInt(year): the leading integer, NaN when there is none.
  match = _LEADING_INT.match(year)
  year_num = int(match.group(1)) if match else None
  if year_num is None or year_num < 2020 or year_num > 2100:
    return _error("Ogiltigt år", 400)
  try:
    config = await load_payroll_config(ctx.session, year_num)
  except Exception:
    return _error(f"Löneuppgifter för {year} saknas", 404)
  return JSONResponse({"data": config})


# ── absence ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def _absence_error(code: str, details: dict[str, Any] | None = None) -> JSONResponse:
  """The registry's message and status. Only the 24h-cap trigger's Swedish text is user-facing detail; the register
  lock passes its details (salary_run_id, locked_dates) through so the calendar can point at the run."""
  entry = get_error_entry(code)
  message = (details or {}).get("message") if code == "ABSENCE_HOURS_CONFLICT" else None
  if message is None:
    message = entry.message_sv if entry is not None else "Något gick fel"
  body: dict[str, Any] = {"error": message, "code": code}
  if code == "SALARY_REGISTER_DATES_LOCKED_BY_RUN" and details:
    body["details"] = details
  return JSONResponse(body, status_code=entry.http_status if entry is not None else 500)


@router.get("/salary/employees/{employee_id}/absence", summary="List absence days", response_model=None)
@with_route_context("salary.employees.absence.list")
async def list_absence(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    query = zod_output(validate_query(request.query_params, AbsenceRangeQuerySchema, log=ctx.log, operation="salary.employees.absence.list"))
  except ValidationFailed as failed:
    return failed.response
  result = await absence.list_absence_days(ctx.session, company_id=ctx.company_id, employee_id=employee_id, from_=query["from"], to=query["to"])
  if not result["ok"]:
    return _absence_error(result["code"], result.get("details"))
  return JSONResponse({"data": result["data"]})


@router.post("/salary/employees/{employee_id}/absence", summary="Upsert an absence day", response_model=None)
@with_route_context("salary.employees.absence.upsert", require_write=True)
async def upsert_absence(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, UpsertAbsenceDaySchema, log=ctx.log, operation="salary.employees.absence.upsert"))
  except ValidationFailed as failed:
    return failed.response
  result = await absence.upsert_absence_day(
    ctx.session,
    company_id=ctx.company_id,
    employee_id=employee_id,
    day={
      "absence_date": body["absence_date"],
      "absence_type": body["absence_type"],
      # Omitted at the f55bc8614 pin means one scheduled day of the employee; 8 (the previous default) until salary ports it.
      "hours": body.get("hours", 8),
      "notes": body.get("notes"),
      "salary_run_employee_id": body.get("salary_run_employee_id"),
    },
  )
  if not result["ok"]:
    return _absence_error(result["code"], result.get("details"))
  return JSONResponse({"data": result["data"]}, status_code=201)


# z.string().regex(/^\d{4}-\d{2}-\d{2}$/), Zod's own message.
type _IsoDate = Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$")]


class _DeleteAbsenceQuery(ZodModel):
  """Two modes: ?date=YYYY-MM-DD&type=... (single row) or ?from=...&to=... (range)."""

  from_: _IsoDate = Field(default=OMIT, alias="from")
  to: _IsoDate = OMIT
  date: _IsoDate = OMIT
  type: AbsenceTypeSchema = OMIT


@router.delete("/salary/employees/{employee_id}/absence", summary="Delete absence days", response_model=None)
@with_route_context("salary.employees.absence.delete", require_write=True)
async def delete_absence(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    query = zod_output(validate_query(request.query_params, _DeleteAbsenceQuery, log=ctx.log, operation="salary.employees.absence.delete"))
  except ValidationFailed as failed:
    return failed.response
  date_, type_, from_, to = query.get("date"), query.get("type"), query.get("from"), query.get("to")
  has_single = bool(date_)
  has_range = bool(from_) and bool(to)
  if not has_single and not has_range:
    return _error("Ange antingen ?date=YYYY-MM-DD&type=... eller ?from=...&to=...", 400)
  result = await absence.delete_absence_range(
    ctx.session,
    company_id=ctx.company_id,
    employee_id=employee_id,
    from_=date_ if has_single else from_,  # type: ignore[arg-type]
    to=date_ if has_single else to,  # type: ignore[arg-type]
    absence_type=type_,
  )
  if not result["ok"]:
    return _absence_error(result["code"], result.get("details"))
  return JSONResponse({"data": {"ok": True, "deleted_count": result["data"]["deleted_count"]}})
