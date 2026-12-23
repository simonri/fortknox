"""Employee register routes (ports of src/app/api/salary/employees/**, salary.api.01):

GET    /salary/employees                     the roster (active only unless ?active=false), personnummer masked
POST   /salary/employees                     create an employee (personnummer validated and encrypted)
GET    /salary/employees/{id}                one employee, masked
PATCH  /salary/employees/{id}                sparse update with the merged-state rules (#3008)
DELETE /salary/employees/{id}                soft delete (is_active = false, BFL 7 kap retention)
GET    /salary/employees/{id}/absence        absence days in a range
POST   /salary/employees/{id}/absence        upsert one absence day
DELETE /salary/employees/{id}/absence        delete one (date, type) row or a date range
"""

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
from api.salary import absence, employee_commands
from api.salary.employee_command_response import employee_command_error_response
from api.salary.employee_commands import SealedIdentity, seal_personnummer
from api.salary.employee_soft_delete import soft_delete_employee
from api.salary.late_days import run_of_payslip
from api.salary.personnummer import mask_employee_for_response
from api.salary.register_locks import SALARY_REGISTER_DATES_LOCKED_BY_RUN, SALARY_REGISTER_LATE_DAY_REFUSED, register_refusal_message_sv
from api.salary.router import router
from api.salary.rows import attempt, json_rows, select_rows

EMPLOYEE_NOT_FOUND = "Anställd hittades inte"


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


@router.post("/salary/employees", summary="Create an employee", response_model=None)
@with_route_context("salary.employees.create", require_write=True)
async def create_employee(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateEmployeeSchema, log=ctx.log, operation="salary.employees.create"))
  except ValidationFailed as failed:
    return failed.response

  # Validated and sealed: the service never sees the plaintext. The rules (EF owner, bank details, jämkning) and the
  # insert are employee_commands, shared with v1 and MCP.
  sealed = seal_personnummer(body.pop("personnummer"))
  if isinstance(sealed, str):
    return _error(sealed, 400)
  result = await employee_commands.create_employee(
    ctx.session,
    company_id=ctx.company_id,
    user_id=ctx.user.id,
    staged={**body, "personnummer_encrypted": sealed.personnummer_encrypted, "personnummer_last4": sealed.personnummer_last4},
    columns="*",
  )
  if not result["ok"]:
    return employee_command_error_response(result)
  return JSONResponse({"data": result["data"]["row"]}, status_code=201)


_EMPLOYEE_ID = {"employee_id": "EMPLOYEE_NOT_FOUND"}


@router.get("/salary/employees/{employee_id}", summary="Get one employee", response_model=None)
@with_route_context("salary.employees.get", uuid_params=_EMPLOYEE_ID)
async def get_employee(ctx: RouteContext, employee_id: str) -> Response:
  found = await select_rows(ctx.session, "employees", {"id": employee_id, "company_id": ctx.company_id})
  if found.error is not None or len(found.rows) != 1:
    return _error(EMPLOYEE_NOT_FOUND, 404)
  return JSONResponse({"data": mask_employee_for_response(json_rows(found)[0])})


@router.patch("/salary/employees/{employee_id}", summary="Update an employee", response_model=None)
@with_route_context("salary.employees.update", require_write=True, uuid_params=_EMPLOYEE_ID)
async def update_employee(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    patch = zod_output(await validate_body(request, UpdateEmployeeSchema, log=ctx.log, operation="salary.employees.update"))
  except ValidationFailed as failed:
    return failed.response

  # personnummer is taken out of the patch: the service never sees a plaintext one, and spreading it would let a
  # falsy-but-present value overwrite the ciphertext. Absent leaves the identity alone; '' / null and a masked display
  # value are refused; 12 digits are validated and re-sealed, refreshing personnummer_last4. This is the only door that
  # offers an identity correction (v1 and MCP keep it immutable).
  identity: SealedIdentity | None = None
  if "personnummer" in patch:
    sealed = seal_personnummer(patch.pop("personnummer"))
    if isinstance(sealed, str):
      return _error(sealed, 400)
    identity = sealed

  result = await employee_commands.update_employee(
    ctx.session, company_id=ctx.company_id, employee_id=employee_id, patch=patch, identity=identity, columns="*", user_id=ctx.user.id
  )
  if not result["ok"]:
    return employee_command_error_response(result)
  return JSONResponse({"data": result["data"]["row"]})


@router.delete("/salary/employees/{employee_id}", summary="Deactivate an employee", response_model=None)
@with_route_context("salary.employees.delete", require_write=True, uuid_params=_EMPLOYEE_ID)
async def delete_employee(ctx: RouteContext, employee_id: str) -> Response:
  # Soft delete only (BFL 7 kap retention), the rule v1 and MCP share. "Not found" is decided by the read, never by a
  # refused write; a legacy incomplete jämkning beslut answers with what to complete or clear (#2697).
  result = await soft_delete_employee(ctx.session, company_id=ctx.company_id, employee_id=employee_id)
  if not result["ok"]:
    return employee_command_error_response(result)
  return JSONResponse({"data": {"id": result["data"]["employee"]["id"], "is_active": False}})


# ── absence ─────────────────────────────────────────────────────────────────────────────────────────────────────────


# The register refusals whose details name runs and dates, not database text.
_REGISTER_REFUSALS = (SALARY_REGISTER_DATES_LOCKED_BY_RUN, SALARY_REGISTER_LATE_DAY_REFUSED)


def _absence_error(code: str, details: dict[str, Any] | None = None) -> JSONResponse:
  """The registry's message and status. Only the 24h-cap trigger's Swedish text is user-facing detail; a register
  refusal is worded from its details (the run, the dates and the way out) and passes them through so the calendar can
  point at the run."""
  entry = get_error_entry(code)
  message = (details or {}).get("message") if code == "ABSENCE_HOURS_CONFLICT" else None
  if message is None:
    message = register_refusal_message_sv(code, details, "dashboard")
  if message is None:
    message = entry.message_sv if entry is not None else "Något gick fel"
  body: dict[str, Any] = {"error": message, "code": code}
  if code in _REGISTER_REFUSALS and details:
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
      "hours": body.get("hours"),
      "notes": body.get("notes"),
      "salary_run_employee_id": body.get("salary_run_employee_id"),
    },
    # A day registered from a payslip's calendar on a date a paid or declared run already read is a late day: that
    # payslip's run takes it.
    carried_to_run_id=await run_of_payslip(ctx.session, ctx.company_id, body.get("salary_run_employee_id")),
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
