"""Per-employee register routes (ports of src/app/api/salary/employees/[id]/{benefits,recurring-lines,opening-balances,
worked-hours}/**, salary.api.01):

  GET    /salary/employees/{id}/benefits                     the active benefits
  POST   /salary/employees/{id}/benefits                     add a benefit
  PATCH  /salary/employees/{id}/benefits/{benefit_id}        update a benefit (merged validity period)
  DELETE /salary/employees/{id}/benefits/{benefit_id}        delete, or switch off a referenced benefit (#2695)
  GET    /salary/employees/{id}/recurring-lines              every recurring line
  POST   /salary/employees/{id}/recurring-lines              add a recurring line
  PATCH  /salary/employees/{id}/recurring-lines/{line_id}    update a recurring line
  DELETE /salary/employees/{id}/recurring-lines/{line_id}    delete, or switch off a referenced line
  GET    /salary/employees/{id}/opening-balances             the cutover balances (data: null when none)
  PUT    /salary/employees/{id}/opening-balances             set the cutover balances
  GET    /salary/employees/{id}/worked-hours                 worked days in a range with the total
  POST   /salary/employees/{id}/worked-hours                 replace one worked day
  DELETE /salary/employees/{id}/worked-hours                 delete one day or a range
  POST   /salary/employees/{id}/worked-hours/batch           the same hours on many dates (207 with conflicts)
"""

from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.responses import Response

from api.common.api_schemas.salary import (
  BatchUpsertWorkedDaysSchema,
  CreateEmployeeBenefitSchema,
  CreateEmployeeRecurringLineSchema,
  OpeningBalancesFieldsSchema,
  UpdateEmployeeBenefitSchema,
  UpdateEmployeeRecurringLineSchema,
  UpsertWorkedDaySchema,
  WorkedHoursRangeQuerySchema,
)
from api.common.error_messages import get_error_message
from api.common.js_error import error_with
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel, ZString, regex, zod_output
from api.money import js_round2
from api.salary import employee_benefits, employee_recurring_lines, opening_balances, worked_days
from api.salary.register_locks import find_run_locking_dates
from api.salary.router import router
from api.salary.rows import attempt, insert_returning, json_rows

EMPLOYEE_NOT_FOUND = "Anställd hittades inte"

_EMPLOYEE_ID = {"employee_id": "EMPLOYEE_NOT_FOUND"}
_BENEFIT_ID = {**_EMPLOYEE_ID, "benefit_id": "NOT_FOUND"}
_LINE_ID = {**_EMPLOYEE_ID, "line_id": "NOT_FOUND"}


def _error(message: Any, status: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status)


# ── benefits ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _benefit_failure(failure: dict[str, Any]) -> JSONResponse:
  """The shared module's failure as this route's `{ error }`: an authored field message as is, every other failure
  rebuilt as an Error with the SQLSTATE so getErrorMessage takes its database path."""
  if failure["code"] == "EMPLOYEE_NOT_FOUND":
    return _error(EMPLOYEE_NOT_FOUND, 404)
  if failure["code"] == "NOT_FOUND":
    return _error("Förmån hittades inte", 404)
  details = failure.get("details") or {}
  if failure["code"] == "VALIDATION_ERROR" and isinstance(details.get("field"), str):
    return _error(str(details.get("message")), 400)
  message = details.get("message")
  pg_code = details.get("pg_code")
  pg_error = error_with(message if isinstance(message, str) else "", **({"code": pg_code} if isinstance(pg_code, str) else {}))
  # A CHECK violation is bad input, not a server fault.
  return _error(get_error_message(pg_error), 400 if failure["code"] == "VALIDATION_ERROR" else 500)


@router.get("/salary/employees/{employee_id}/benefits", summary="List an employee's active benefits", response_model=None)
@with_route_context("salary.employees.benefits.list", uuid_params=_EMPLOYEE_ID)
async def list_benefits(ctx: RouteContext, employee_id: str) -> Response:
  # Active rows only: the register the panel adds to and removes from (#2695).
  result = await employee_benefits.list_employee_benefits(ctx.session, company_id=ctx.company_id, employee_id=employee_id, active=True)
  if not result["ok"]:
    return _benefit_failure(result)
  return JSONResponse({"data": result["data"]})


@router.post("/salary/employees/{employee_id}/benefits", summary="Add a benefit", response_model=None)
@with_route_context("salary.employees.benefits.create", require_write=True, uuid_params=_EMPLOYEE_ID)
async def create_benefit(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateEmployeeBenefitSchema, log=ctx.log, operation="salary.employees.benefits.create"))
  except ValidationFailed as failed:
    return failed.response
  result = await employee_benefits.create_employee_benefit(ctx.session, company_id=ctx.company_id, employee_id=employee_id, user_id=ctx.user.id, body=body)
  if not result["ok"]:
    return _benefit_failure(result)
  outcome = result["data"]
  return JSONResponse({"data": outcome["row"] if outcome["committed"] else outcome["preview"]}, status_code=201)


@router.patch("/salary/employees/{employee_id}/benefits/{benefit_id}", summary="Update a benefit", response_model=None)
@with_route_context("salary.employees.benefits.update", require_write=True, uuid_params=_BENEFIT_ID)
async def update_benefit(request: Request, ctx: RouteContext, employee_id: str, benefit_id: str) -> Response:
  try:
    patch = zod_output(await validate_body(request, UpdateEmployeeBenefitSchema, log=ctx.log, operation="salary.employees.benefits.update"))
  except ValidationFailed as failed:
    return failed.response
  result = await employee_benefits.update_employee_benefit(ctx.session, company_id=ctx.company_id, employee_id=employee_id, benefit_id=benefit_id, patch=patch)
  if not result["ok"]:
    return _benefit_failure(result)
  outcome = result["data"]
  return JSONResponse({"data": outcome["row"] if outcome["committed"] else outcome["preview"]})


@router.delete("/salary/employees/{employee_id}/benefits/{benefit_id}", summary="Delete a benefit", response_model=None)
@with_route_context("salary.employees.benefits.delete", require_write=True, uuid_params=_BENEFIT_ID)
async def delete_benefit(ctx: RouteContext, employee_id: str, benefit_id: str) -> Response:
  result = await employee_benefits.delete_employee_benefit(ctx.session, company_id=ctx.company_id, employee_id=employee_id, benefit_id=benefit_id)
  if not result["ok"]:
    return _benefit_failure(result)
  outcome = result["data"]
  deleted = bool(outcome["committed"] and outcome["deleted"])
  deactivated = bool(outcome["committed"] and outcome.get("deactivated") is True)
  if not deleted and not deactivated:
    return _error("Förmån hittades inte", 404)
  return JSONResponse({"data": {"id": benefit_id, "deleted": deleted, "deactivated": deactivated}})


# ── recurring lines ─────────────────────────────────────────────────────────────────────────────────────────────────


def _recurring_failure(failure: dict[str, Any]) -> JSONResponse:
  code = failure["code"]
  if code == "EMPLOYEE_NOT_FOUND":
    return _error(EMPLOYEE_NOT_FOUND, 404)
  if code == "NOT_FOUND":
    return _error("Raden hittades inte", 404)
  if code == "VALIDATION_ERROR":
    issues = (failure.get("details") or {}).get("issues")
    message = issues[0]["message"] if issues else get_error_message(failure.get("cause"))
    return _error(message, 400)
  return _error(get_error_message(failure.get("cause")), 500)


@router.get("/salary/employees/{employee_id}/recurring-lines", summary="List an employee's recurring lines", response_model=None)
@with_route_context("salary.employees.recurring_lines.list", uuid_params=_EMPLOYEE_ID)
async def list_recurring_lines(ctx: RouteContext, employee_id: str) -> Response:
  result = await employee_recurring_lines.list_employee_recurring_lines(ctx.session, company_id=ctx.company_id, employee_id=employee_id)
  if not result["ok"]:
    return _recurring_failure(result)
  return JSONResponse({"data": result["data"]})


@router.post("/salary/employees/{employee_id}/recurring-lines", summary="Add a recurring line", response_model=None)
@with_route_context("salary.employees.recurring_lines.create", require_write=True, uuid_params=_EMPLOYEE_ID)
async def create_recurring_line(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateEmployeeRecurringLineSchema, log=ctx.log, operation="salary.employees.recurring_lines.create"))
  except ValidationFailed as failed:
    return failed.response
  result = await employee_recurring_lines.create_employee_recurring_line(
    ctx.session, company_id=ctx.company_id, employee_id=employee_id, user_id=ctx.user.id, body=body
  )
  if not result["ok"]:
    return _recurring_failure(result)
  return JSONResponse({"data": result["data"]}, status_code=201)


@router.patch("/salary/employees/{employee_id}/recurring-lines/{line_id}", summary="Update a recurring line", response_model=None)
@with_route_context("salary.employees.recurring_lines.update", require_write=True, uuid_params=_LINE_ID)
async def update_recurring_line(request: Request, ctx: RouteContext, employee_id: str, line_id: str) -> Response:
  try:
    patch = zod_output(await validate_body(request, UpdateEmployeeRecurringLineSchema, log=ctx.log, operation="salary.employees.recurring_lines.update"))
  except ValidationFailed as failed:
    return failed.response
  result = await employee_recurring_lines.update_employee_recurring_line(
    ctx.session, company_id=ctx.company_id, employee_id=employee_id, line_id=line_id, patch=patch
  )
  if not result["ok"]:
    return _recurring_failure(result)
  return JSONResponse({"data": result["data"]})


@router.delete("/salary/employees/{employee_id}/recurring-lines/{line_id}", summary="Delete a recurring line", response_model=None)
@with_route_context("salary.employees.recurring_lines.delete", require_write=True, uuid_params=_LINE_ID)
async def delete_recurring_line(ctx: RouteContext, employee_id: str, line_id: str) -> Response:
  result = await employee_recurring_lines.delete_employee_recurring_line(ctx.session, company_id=ctx.company_id, employee_id=employee_id, line_id=line_id)
  if not result["ok"]:
    return _recurring_failure(result)
  return JSONResponse({"data": result["data"]})


# ── opening balances ────────────────────────────────────────────────────────────────────────────────────────────────


def _registry_error(code: str, message: str | None = None) -> JSONResponse:
  entry = get_error_entry(code)
  text = message if message is not None else (entry.message_sv if entry is not None else "Något gick fel")
  return JSONResponse({"error": text, "code": code}, status_code=entry.http_status if entry is not None else 500)


@router.get("/salary/employees/{employee_id}/opening-balances", summary="An employee's cutover opening balances", response_model=None)
@with_route_context("salary.employees.opening-balances.get", uuid_params=_EMPLOYEE_ID)
async def get_opening_balances(ctx: RouteContext, employee_id: str) -> Response:
  result = await opening_balances.get_opening_balances(ctx.session, company_id=ctx.company_id, employee_id=employee_id)
  if not result["ok"]:
    return _registry_error(result["code"])
  data = result["data"]
  if data:
    return JSONResponse({"data": data, "locked": data["locked"], "locked_by_run_id": data["locked_by_run_id"]})
  # The booked-run lock applies before any row exists: without it the form renders editable for a save PUT answers 409
  # (crm#1788).
  locks = await opening_balances.get_locking_runs(ctx.session, ctx.company_id, [employee_id])
  if not locks["ok"]:
    return _registry_error(locks["code"])
  return JSONResponse({"data": None, "locked": employee_id in locks["data"], "locked_by_run_id": locks["data"].get(employee_id)})


@router.put("/salary/employees/{employee_id}/opening-balances", summary="Set an employee's cutover opening balances", response_model=None)
@with_route_context("salary.employees.opening-balances.set", require_write=True, uuid_params=_EMPLOYEE_ID)
async def set_opening_balances(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    fields = zod_output(await validate_body(request, OpeningBalancesFieldsSchema, log=ctx.log, operation="salary.employees.opening-balances.set"))
  except ValidationFailed as failed:
    return failed.response
  result = await opening_balances.set_opening_balances_bulk(
    ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, items=[{"employee_id": employee_id, **fields}]
  )
  if not result["ok"]:
    item_errors = result.get("itemErrors") or []
    item_error = item_errors[0] if item_errors else None
    return _registry_error(item_error["code"] if item_error else result["code"], item_error["message"] if item_error else None)
  return JSONResponse({"data": result["data"]["rows"][0]})


# ── worked hours ────────────────────────────────────────────────────────────────────────────────────────────────────

_LOCKED_FALLBACK = "Datumen är låsta av en lönekörning"


def _worked_failure(failure: dict[str, Any], conflict_status: int | None = None) -> JSONResponse:
  if failure["code"] == "EMPLOYEE_NOT_FOUND":
    return _error(EMPLOYEE_NOT_FOUND, 404)
  if failure["code"] == "SALARY_REGISTER_DATES_LOCKED_BY_RUN":
    entry = get_error_entry(failure["code"])
    return JSONResponse(
      {"error": entry.message_sv if entry is not None else _LOCKED_FALLBACK, "code": failure["code"], "details": failure.get("details")},
      status_code=entry.http_status if entry is not None else 409,
    )
  details = failure.get("details") or {}
  pg_error = {"code": details.get("pg_code"), "message": details.get("message")}
  is_conflict = conflict_status is not None and failure["code"] in ("WORKED_HOURS_CONFLICT", "VALIDATION_ERROR")
  return _error(get_error_message(pg_error), conflict_status if is_conflict and conflict_status is not None else 500)


@router.get("/salary/employees/{employee_id}/worked-hours", summary="Worked days in a range", response_model=None)
@with_route_context("salary.employees.worked_hours.list")
async def list_worked_hours(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    query = zod_output(validate_query(request.query_params, WorkedHoursRangeQuerySchema, log=ctx.log, operation="salary.employees.worked_hours.list"))
  except ValidationFailed as failed:
    return failed.response
  result = await worked_days.list_worked_days(ctx.session, company_id=ctx.company_id, employee_id=employee_id, from_=query["from"], to=query["to"])
  if not result["ok"]:
    return _worked_failure(result)
  data = result["data"]
  total: Any = 0
  for day in data:
    total = js_round2(float(total) + float(day["hours"]))
  total_hours = float(total)
  return JSONResponse({"data": data, "total_hours": int(total_hours) if total_hours.is_integer() else total_hours})


@router.post("/salary/employees/{employee_id}/worked-hours", summary="Replace one worked day", response_model=None)
@with_route_context("salary.employees.worked_hours.upsert", require_write=True)
async def upsert_worked_hours(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, UpsertWorkedDaySchema, log=ctx.log, operation="salary.employees.worked_hours.upsert"))
  except ValidationFailed as failed:
    return failed.response
  result = await worked_days.replace_worked_day(
    ctx.session,
    company_id=ctx.company_id,
    employee_id=employee_id,
    day={
      "work_date": body["work_date"],
      # Omitted at the f55bc8614 pin means one scheduled day of the employee; 8 (the previous default) until salary ports it.
      "hours": body.get("hours", 8),
      "notes": body.get("notes"),
      "salary_run_employee_id": body.get("salary_run_employee_id"),
      "start_time": body.get("start_time"),
      "end_time": body.get("end_time"),
    },
  )
  if not result["ok"]:
    return _worked_failure(result, 409)
  return JSONResponse({"data": result["data"]}, status_code=201)


# z.string().regex(/^\d{4}-\d{2}-\d{2}$/), Zod's own message.
type _IsoDate = Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$")]


class _DeleteWorkedQuery(ZodModel):
  from_: _IsoDate = Field(default=OMIT, alias="from")
  to: _IsoDate = OMIT
  date: _IsoDate = OMIT


@router.delete("/salary/employees/{employee_id}/worked-hours", summary="Delete worked days", response_model=None)
@with_route_context("salary.employees.worked_hours.delete", require_write=True)
async def delete_worked_hours(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  try:
    query = zod_output(validate_query(request.query_params, _DeleteWorkedQuery, log=ctx.log, operation="salary.employees.worked_hours.delete"))
  except ValidationFailed as failed:
    return failed.response
  date_, from_, to = query.get("date"), query.get("from"), query.get("to")
  has_single = bool(date_)
  has_range = bool(from_) and bool(to)
  if not has_single and not has_range:
    return _error("Ange antingen ?date=YYYY-MM-DD eller ?from=...&to=...", 400)
  result = await worked_days.delete_worked_days_range(
    ctx.session,
    company_id=ctx.company_id,
    employee_id=employee_id,
    from_=date_ if has_single else from_,  # type: ignore[arg-type]
    to=date_ if has_single else to,  # type: ignore[arg-type]
  )
  if not result["ok"]:
    return _worked_failure(result)
  return JSONResponse({"data": {"ok": True}})


@router.post("/salary/employees/{employee_id}/worked-hours/batch", summary="The same hours on many dates", response_model=None)
@with_route_context("salary.employees.worked_hours.batch", require_write=True)
async def batch_worked_hours(request: Request, ctx: RouteContext, employee_id: str) -> Response:
  company_id = ctx.company_id
  employee = await worked_days.assert_worked_days_employee(ctx.session, company_id, employee_id)
  if not employee["ok"]:
    return _error(EMPLOYEE_NOT_FOUND, 404)

  try:
    body = zod_output(await validate_body(request, BatchUpsertWorkedDaysSchema, log=ctx.log, operation="salary.employees.worked_hours.batch"))
  except ValidationFailed as failed:
    return failed.response

  unique_dates = list(dict.fromkeys(body["dates"]))

  # One check up front, before anything is deleted: a locked date refuses the whole batch.
  lock = await find_run_locking_dates(ctx.session, company_id, unique_dates)
  if not lock["ok"]:
    return _error(get_error_message(lock["details"]), 500)
  if lock["lock"]:
    entry = get_error_entry("SALARY_REGISTER_DATES_LOCKED_BY_RUN")
    return JSONResponse(
      {"error": entry.message_sv if entry is not None else _LOCKED_FALLBACK, "code": "SALARY_REGISTER_DATES_LOCKED_BY_RUN", "details": lock["lock"]},
      status_code=entry.http_status if entry is not None else 409,
    )

  existing_rows = await attempt(
    ctx.session,
    "SELECT work_date, hours, notes, salary_run_employee_id, start_time, end_time FROM salary_worked_days "
    + "WHERE company_id = :c AND employee_id = CAST(:e AS uuid) AND work_date::text = ANY(CAST(:dates AS text[]))",
    {"c": company_id, "e": employee_id, "dates": unique_dates},
  )
  if existing_rows.error is not None:
    return _error(get_error_message(existing_rows.error), 500)
  existing_by_date = {row["work_date"]: row for row in json_rows(existing_rows)}

  body_shift = (
    {"start_time": body["start_time"], "end_time": body["end_time"]} if body.get("start_time") is not None and body.get("end_time") is not None else None
  )

  deleted = await attempt(
    ctx.session,
    "DELETE FROM salary_worked_days WHERE company_id = :c AND employee_id = CAST(:e AS uuid) AND work_date::text = ANY(CAST(:dates AS text[]))",
    {"c": company_id, "e": employee_id, "dates": unique_dates},
  )
  if deleted.error is not None:
    return _error(get_error_message(deleted.error), 500)

  def row_for(work_date: str, hours: Any, notes: Any, run_employee: Any, start: Any, end: Any) -> dict[str, Any]:
    return {
      "company_id": str(company_id),
      "employee_id": employee_id,
      "work_date": work_date,
      "hours": hours,
      "notes": notes,
      "salary_run_employee_id": run_employee,
      "start_time": start,
      "end_time": end,
    }

  async def restore_day(existing: dict[str, Any]) -> Any:
    restored = await insert_returning(
      ctx.session,
      "salary_worked_days",
      row_for(existing["work_date"], existing["hours"], existing["notes"], existing["salary_run_employee_id"], existing["start_time"], existing["end_time"]),
      returning="id",
    )
    return restored.error

  async def restore_remaining(from_index: int) -> None:
    for j in range(from_index, len(unique_dates)):
      existing = existing_by_date.get(unique_dates[j])
      if existing is None:
        continue
      restore_error = await restore_day(existing)
      if restore_error is not None:
        ctx.log.error(
          "worked-hours batch: failed to restore a deleted row after an aborted batch",
          employeeId=employee_id,
          workDate=existing["work_date"],
          error=get_error_message(restore_error),
        )

  conflicts: list[dict[str, Any]] = []
  inserted = 0
  for i, work_date in enumerate(unique_dates):
    existing = existing_by_date.get(work_date)
    shift = body_shift or {"start_time": (existing or {}).get("start_time"), "end_time": (existing or {}).get("end_time")}
    notes = body.get("notes") if body.get("notes") is not None else (existing or {}).get("notes")
    run_employee = body.get("salary_run_employee_id") if body.get("salary_run_employee_id") is not None else (existing or {}).get("salary_run_employee_id")
    result = await insert_returning(
      ctx.session, "salary_worked_days", row_for(work_date, body.get("hours", 8), notes, run_employee, shift["start_time"], shift["end_time"]), returning="id"
    )
    if result.error is not None:
      classified = worked_days.map_worked_days_write_error(result.error)["code"]
      if classified in ("WORKED_HOURS_CONFLICT", "VALIDATION_ERROR"):
        if existing is not None:
          restore_error = await restore_day(existing)
          if restore_error is not None:
            await restore_remaining(i + 1)
            return JSONResponse({"error": get_error_message(restore_error), "inserted": inserted, "conflicts": conflicts}, status_code=500)
        conflicts.append({"date": work_date, "reason": get_error_message(result.error)})
        continue
      await restore_remaining(i)
      return JSONResponse({"error": get_error_message(result.error), "inserted": inserted, "conflicts": conflicts}, status_code=500)
    inserted += 1

  return JSONResponse({"data": {"inserted": inserted, "conflicts": conflicts}}, status_code=207 if conflicts else 201)
