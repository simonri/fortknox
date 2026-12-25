"""Salary-run routes ported in the salary.api.01 fix round: approve (port of src/app/api/salary/runs/[id]/approve/
route.ts), the run's roster (runs/[id]/employees/route.ts, runs/[id]/employees/[employeeId]/route.ts) and the
payslip's open expense claims (runs/[id]/employees/[employeeId]/expense-claims/route.ts)."""

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.common.api_schemas.salary import AddEmployeeToRunSchema, SalaryEmployeeOverrideSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.salary import run_employees
from api.salary.approve_run import approve_reviewed_salary_run
from api.salary.expense_claim_lines import attach_open_expense_claims
from api.salary.payment_endpoints import js_json
from api.salary.personnummer import mask_employee_for_response
from api.salary.refresh_run_totals import refresh_run_totals
from api.salary.router import router
from api.salary.rows import attempt, json_row, update_returning

_RUN_EMPLOYEE = {"run_id": "SALARY_RUN_NOT_FOUND", "employee_id": "SALARY_RUN_EMPLOYEE_NOT_FOUND"}


@router.post("/salary/runs/{run_id}/approve", summary="Approve a salary run in review", response_model=None)
@with_route_context("salary.run.approve", require_write=True)
async def approve_run(request: Request, ctx: RouteContext, run_id: str) -> Response:
  """review -> approved (the authorization, after the pre-approve validation). ?force=true passes the overridable
  "bank details missing or invalid" guard: the payment-file generators hard-block on their own. The rules and the step
  are api.salary.approve_run, shared with the v1 :approve verb and the MCP book tool."""
  result = await approve_reviewed_salary_run(
    ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, salary_run_id=run_id, log=ctx.log, force=request.query_params.get("force") == "true"
  )
  if result.ok:
    return JSONResponse({"data": result.run, "warnings": result.warnings})
  if result.db_error is not None:
    return error_response(result.db_error, ctx.log, request_id=ctx.request_id)
  verdict = result.verdict
  # The run page reads these two bodies flat: details is the list it shows, overridable whether it offers "Godkänn ändå".
  if result.code == "SALARY_APPROVE_BLOCKED" and verdict is not None:
    return JSONResponse(
      {
        "error": "Valideringsfel: korrigera innan godkännande",
        "details": verdict.blocking,
        "warnings": verdict.warnings,
        "code": "SALARY_APPROVE_BLOCKED",
        "overridable": False,
      },
      status_code=400,
    )
  if result.code == "SALARY_APPROVE_BANK_DETAILS_MISSING" and verdict is not None:
    return JSONResponse(
      {
        "error": "Bankuppgifter saknas eller är ogiltiga för en eller flera anställda",
        "details": verdict.bank_details,
        "warnings": verdict.warnings,
        "code": "SALARY_APPROVE_BANK_DETAILS_MISSING",
        "overridable": True,
      },
      status_code=400,
    )
  return error_response_from_code(result.code, ctx.log, request_id=ctx.request_id, details=UNDEFINED if result.details is None else result.details)


@router.post(
  "/salary/runs/{run_id}/employees/{employee_id}/expense-claims", summary="Put the employee's open expense claims on the payslip", response_model=None
)
@with_route_context("salary.run.employee.expense_claims.add", require_write=True, uuid_params=_RUN_EMPLOYEE)
async def add_run_employee_expense_claims(ctx: RouteContext, run_id: str, employee_id: str) -> Response:
  """ "Lägg till öppna utlägg" (#2331): the server resolves the claims, a client never sends amounts. Booking the run
  later marks exactly these claims paid."""
  outcome = await attach_open_expense_claims(ctx.session, ctx.log, company_id=ctx.company_id, salary_run_id=run_id, employee_id=employee_id)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return js_json({"data": outcome.preview})
  return js_json({"data": outcome.data}, 201)


def _registry_failure(code: str) -> JSONResponse:
  entry = get_error_entry(code)
  return JSONResponse(
    {"error": entry.message_sv if entry is not None else "Något gick fel", "code": code}, status_code=entry.http_status if entry is not None else 500
  )


@router.post("/salary/runs/{run_id}/employees", summary="Add an employee to a draft salary run", response_model=None)
@with_route_context("salary.run.employee.add", require_write=True)
async def add_run_employee(request: Request, ctx: RouteContext, run_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, AddEmployeeToRunSchema, log=ctx.log, operation="salary.run.employee.add"))
  except ValidationFailed as failed:
    return failed.response
  result = await run_employees.add_employee_to_run(
    ctx.session, company_id=ctx.company_id, salary_run_id=run_id, employee_id=body["employee_id"], hours_worked=body.get("hours_worked")
  )
  if not result["ok"]:
    return _registry_failure(result["code"])
  return js_json({"data": result["data"]}, 201)


@router.get("/salary/runs/{run_id}/employees/{employee_id}", summary="One employee's pay spec within a salary run", response_model=None)
@with_route_context("salary.run.employee.get", uuid_params=_RUN_EMPLOYEE)
async def get_run_employee(ctx: RouteContext, run_id: str, employee_id: str) -> Response:
  found = await attempt(
    ctx.session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT to_jsonb(e) FROM employees e WHERE e.id = sre.employee_id),
        'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.sort_order, li.created_at, li.id)
                                FROM salary_line_items li WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
      ) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:r AS text) AS uuid) AND sre.employee_id = CAST(CAST(:e AS text) AS uuid) AND sre.company_id = :c
    """,
    {"r": run_id, "e": employee_id, "c": ctx.company_id},
  )
  if found.error is None and len(found.rows) > 1:
    return JSONResponse({"error": get_error_message(RuntimeError("JSON object requested, multiple (or no) rows returned"))}, status_code=500)
  if found.error is not None:
    return JSONResponse({"error": get_error_message(found.error)}, status_code=500)
  if not found.rows:
    return JSONResponse({"error": "Anställd hittades inte i lönekörningen"}, status_code=404)
  data = found.rows[0]["row"]
  data = data if isinstance(data, dict) else json_parse(data)
  # The ciphertext and personnummer_last4 never reach the browser: the masked form rides under personnummer_masked.
  masked = {**data, "employee": mask_employee_for_response(data["employee"]) if data.get("employee") else data.get("employee")}
  return JSONResponse({"data": masked})


@router.patch("/salary/runs/{run_id}/employees/{employee_id}", summary="Edit one employee's salary or overrides in a run", response_model=None)
@with_route_context("salary.run.employee.update", require_write=True, uuid_params=_RUN_EMPLOYEE)
async def update_run_employee(request: Request, ctx: RouteContext, run_id: str, employee_id: str) -> Response:
  """monthly_salary or hours_worked, this month's base pay (draft only), or the tax/avgifter overrides (review only),
  never both in one request."""
  try:
    parsed = zod_output(await validate_body(request, SalaryEmployeeOverrideSchema, log=ctx.log, operation="salary.run.employee.update"))
  except ValidationFailed as failed:
    return failed.response
  # `!== undefined` in the TS: a key the caller sent, null included (null clears an override).
  wants_hours = "hours_worked" in parsed
  wants_salary_edit = "monthly_salary" in parsed or wants_hours
  wants_override = any(k in parsed for k in ("tax_withheld_override", "avgifter_amount_override", "avgifter_basis_override", "reason"))
  if wants_salary_edit and wants_override:
    return JSONResponse({"error": "Kan inte ändra månadslön och skatte-/avgiftsjustering i samma anrop."}, status_code=400)

  if wants_salary_edit:
    # Both fields go through: the service refuses a request carrying both.
    result = await run_employees.set_run_employee_salary(
      ctx.session,
      company_id=ctx.company_id,
      salary_run_id=run_id,
      employee_id=employee_id,
      monthly_salary=parsed.get("monthly_salary"),
      hours_worked=parsed.get("hours_worked"),
      has_monthly="monthly_salary" in parsed,
      has_hours=wants_hours,
    )
    if not result["ok"]:
      code = result["code"]
      if code == "SALARY_RUN_NOT_FOUND":
        return JSONResponse({"error": "Lönekörning hittades inte"}, status_code=404)
      if code == "SALARY_RUN_EMPLOYEES_NOT_DRAFT":
        return JSONResponse({"error": "Månadslönen kan bara redigeras medan lönekörningen är ett utkast."}, status_code=400)
      if code == "SALARY_RUN_EMPLOYEE_NOT_FOUND":
        return JSONResponse({"error": "Anställd hittades inte i lönekörningen"}, status_code=404)
      if code == "SALARY_RUN_SALARY_FIELD_MISMATCH" and not wants_hours:
        return JSONResponse({"error": "Månadslön kan bara sättas för månadsavlönade. Timavlönade får sin lön från arbetade timmar."}, status_code=400)
      # The hours refusals carry their own Swedish reason and status.
      if code in ("SALARY_RUN_HOURS_FROM_CALENDAR", "SALARY_RUN_HOURLY_RATE_MISSING", "SALARY_RUN_SALARY_FIELD_MISMATCH"):
        return _registry_failure(code)
      return JSONResponse({"error": get_error_message(result.get("details"))}, status_code=400)
    data = result["data"]
    return js_json(
      {
        "data": {
          "id": data["salary_run_employee_id"],
          "employment_degree": data["employment_degree"],
          "salary_type": data["salary_type"],
          "monthly_salary": data["monthly_salary"],
          "hours_worked": data["hours_worked"],
        }
      }
    )

  run = await attempt(
    ctx.session, "SELECT id, status FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": ctx.company_id}
  )
  if run.error is not None or len(run.rows) != 1:
    return JSONResponse({"error": "Lönekörning hittades inte"}, status_code=404)
  if run.rows[0]["status"] != "review":
    return JSONResponse({"error": "Justering av skatt/avgifter är bara tillåten i granskningsläge (review)."}, status_code=400)

  # Only the fields the caller sent, so unrelated overrides are not nulled.
  patch: dict[str, Any] = {}
  for key in ("tax_withheld_override", "avgifter_amount_override", "avgifter_basis_override"):
    if key in parsed:
      patch[key] = parsed[key]
  if "reason" in parsed:
    patch["override_reason"] = parsed["reason"]
  updated = await update_returning(
    ctx.session,
    "salary_run_employees",
    patch,
    {"salary_run_id": run_id, "employee_id": employee_id, "company_id": ctx.company_id},
    returning="id, tax_withheld, tax_withheld_override, avgifter_amount, avgifter_amount_override, avgifter_basis, avgifter_basis_override, override_reason",
  )
  if updated.error is None and len(updated.rows) > 1:
    return JSONResponse({"error": get_error_message(RuntimeError("JSON object requested, multiple (or no) rows returned"))}, status_code=400)
  if updated.error is not None:
    return JSONResponse({"error": get_error_message(updated.error)}, status_code=400)
  if not updated.rows:
    return JSONResponse({"error": "Anställd hittades inte i lönekörningen"}, status_code=404)

  # An override moves tax, net, avgifter and employer cost, so the stored run totals follow. The override is already
  # saved: a failed refresh is logged and answers run_totals null, never a 500.
  run_totals = None
  try:
    run_totals = await refresh_run_totals(ctx.session, ctx.company_id, run_id)
    if run_totals is None:
      ctx.log.warning("run totals not refreshed: run left review before the write", salaryRunId=run_id)
  except Exception:
    ctx.log.exception("run totals refresh failed after an override was saved", salaryRunId=run_id)
  return js_json({"data": {**json_row(updated.rows[0]), "run_totals": run_totals}})


@router.delete("/salary/runs/{run_id}/employees/{employee_id}", summary="Remove an employee from a draft salary run", response_model=None)
@with_route_context("salary.run.employee.delete", require_write=True, uuid_params=_RUN_EMPLOYEE)
async def delete_run_employee(ctx: RouteContext, run_id: str, employee_id: str) -> Response:
  result = await run_employees.remove_employee_from_run(ctx.session, company_id=ctx.company_id, salary_run_id=run_id, employee_id=employee_id)
  if not result["ok"]:
    return _registry_failure(result["code"])
  return JSONResponse({"data": {"deleted": True}})
