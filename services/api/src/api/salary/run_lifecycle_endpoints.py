"""Salary-run routes ported in the salary.api.01 fix round: approve (port of src/app/api/salary/runs/[id]/approve/
route.ts), the run's roster (runs/[id]/employees/route.ts, runs/[id]/employees/[employeeId]/route.ts) and the
payslip's open expense claims (runs/[id]/employees/[employeeId]/expense-claims/route.ts)."""

from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.common.api_schemas.salary import AddEmployeeToRunSchema, SalaryEmployeeOverrideSchema
from api.common.error_messages import get_error_message
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.events.bus import event_bus
from api.events.types import SalaryRunApproved, event
from api.salary import run_employees
from api.salary.expense_claim_lines import attach_open_expense_claims
from api.salary.payment.bank_account import employee_bank_details_remark
from api.salary.payment.effective_net import effective_net_payout_double
from api.salary.payment_endpoints import js_json
from api.salary.personnummer import mask_employee_for_response
from api.salary.router import router
from api.salary.rows import attempt, json_row, json_rows, update_returning
from api.salary.ytd import refresh_run_ytd


def _iso_now() -> str:
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


@router.post("/salary/runs/{run_id}/approve", summary="Approve a salary run in review", response_model=None)
@with_route_context("salary.run.approve", require_write=True)
async def approve_run(request: Request, ctx: RouteContext, run_id: str) -> Response:
  """review -> approved (the authorization, after the pre-approve validation). ?force=true passes the overridable
  "bank details missing or invalid" guard: the payment-file generators hard-block on their own."""
  force = request.query_params.get("force") == "true"

  run = await attempt(
    ctx.session,
    "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'review'",
    {"id": run_id, "c": ctx.company_id},
  )
  if run.error is not None or len(run.rows) != 1:
    return JSONResponse({"error": "Lönekörningen måste vara i granskningsstatus"}, status_code=400)

  # The read's error is not checked in the TS either: a failed read validates an empty roster.
  employees = await attempt(
    ctx.session,
    "SELECT sre.*, (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name, 'clearing_number', e.clearing_number, "
    + "'bank_account_number', e.bank_account_number, 'email', e.email) FROM employees e WHERE e.id = sre.employee_id) AS employee "
    + "FROM salary_run_employees sre WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c "
    + "ORDER BY sre.created_at, sre.ctid",
    {"id": run_id, "c": ctx.company_id},
  )

  blocking_errors: list[str] = []
  bank_detail_errors: list[str] = []
  warnings: list[str] = []
  for sre in json_rows(employees) if employees.error is None else []:
    emp: dict[str, Any] | None = sre.get("employee")
    if not emp:
      continue
    name = f"{emp['first_name']} {emp['last_name']}"
    # Bank details only matter for an actual payout: a zero net produces no payment-file line.
    remark = employee_bank_details_remark(name, emp.get("clearing_number"), emp.get("bank_account_number")) if effective_net_payout_double(sre) > 0 else None
    if remark:
      bank_detail_errors.append(remark)
    if not sre.get("calculation_breakdown"):
      blocking_errors.append(f"{name}: Beräkning saknas, kör beräkning först")
    if not emp.get("email"):
      warnings.append(f"{name}: E-post saknas, lönebesked kan inte skickas")

  if blocking_errors:
    return JSONResponse(
      {
        "error": "Valideringsfel: korrigera innan godkännande",
        "details": blocking_errors,
        "warnings": warnings,
        "code": "SALARY_APPROVE_BLOCKED",
        "overridable": False,
      },
      status_code=400,
    )
  if bank_detail_errors and not force:
    return JSONResponse(
      {
        "error": "Bankuppgifter saknas eller är ogiltiga för en eller flera anställda",
        "details": bank_detail_errors,
        "warnings": warnings,
        "code": "SALARY_APPROVE_BANK_DETAILS_MISSING",
        "overridable": True,
      },
      status_code=400,
    )

  approve_warnings = [*bank_detail_errors, *warnings] if force else warnings
  updated = await update_returning(
    ctx.session,
    "salary_runs",
    {"status": "approved", "approved_by": str(ctx.user.id), "approved_at": _iso_now()},
    {"id": run_id, "company_id": ctx.company_id, "status": "review"},
  )
  if updated.error is not None or len(updated.rows) != 1:
    return JSONResponse({"error": "Kunde inte godkänna lönekörningen"}, status_code=500)

  # Approval is the first status lönebesked can be sent from: bring the payslip's Ackumulerat up to date. Non-fatal.
  ytd_refresh = await refresh_run_ytd(ctx.session, company_id=ctx.company_id, salary_run_id=run_id)
  if not ytd_refresh["ok"]:
    ctx.log.warning("YTD refresh failed after approval", salaryRunId=run_id, message=ytd_refresh["message"])

  await event_bus.emit(
    event(SalaryRunApproved(salary_run_id=run_id, approved_by=str(ctx.user.id), user_id=str(ctx.user.id), company_id=str(ctx.company_id))),
    session=ctx.session,
  )
  return JSONResponse({"data": json_row(updated.rows[0]), "warnings": approve_warnings})


@router.post(
  "/salary/runs/{run_id}/employees/{employee_id}/expense-claims", summary="Put the employee's open expense claims on the payslip", response_model=None
)
@with_route_context("salary.run.employee.expense_claims.add", require_write=True)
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
@with_route_context("salary.run.employee.get")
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
@with_route_context("salary.run.employee.update", require_write=True)
async def update_run_employee(request: Request, ctx: RouteContext, run_id: str, employee_id: str) -> Response:
  """monthly_salary (draft only) or the tax/avgifter overrides (review only), never both in one request."""
  try:
    parsed = zod_output(await validate_body(request, SalaryEmployeeOverrideSchema, log=ctx.log, operation="salary.run.employee.update"))
  except ValidationFailed as failed:
    return failed.response
  # `!== undefined` in the TS: a key the caller sent, null included (null clears an override).
  wants_salary_edit = "monthly_salary" in parsed
  wants_override = any(k in parsed for k in ("tax_withheld_override", "avgifter_amount_override", "avgifter_basis_override", "reason"))
  if wants_salary_edit and wants_override:
    return JSONResponse({"error": "Kan inte ändra månadslön och skatte-/avgiftsjustering i samma anrop."}, status_code=400)

  if wants_salary_edit:
    result = await run_employees.set_run_employee_salary(
      ctx.session,
      company_id=ctx.company_id,
      salary_run_id=run_id,
      employee_id=employee_id,
      monthly_salary=parsed["monthly_salary"],
      has_monthly=True,
      has_hours=False,
    )
    if not result["ok"]:
      code = result["code"]
      if code == "SALARY_RUN_NOT_FOUND":
        return JSONResponse({"error": "Lönekörning hittades inte"}, status_code=404)
      if code == "SALARY_RUN_EMPLOYEES_NOT_DRAFT":
        return JSONResponse({"error": "Månadslönen kan bara redigeras medan lönekörningen är ett utkast."}, status_code=400)
      if code == "SALARY_RUN_EMPLOYEE_NOT_FOUND":
        return JSONResponse({"error": "Anställd hittades inte i lönekörningen"}, status_code=404)
      if code == "SALARY_RUN_SALARY_FIELD_MISMATCH":
        return JSONResponse({"error": "Månadslön kan bara sättas för månadsavlönade. Timavlönade får sin lön från arbetade timmar."}, status_code=400)
      return JSONResponse({"error": get_error_message(result.get("details"))}, status_code=400)
    data = result["data"]
    return js_json(
      {
        "data": {
          "id": data["salary_run_employee_id"],
          "employment_degree": data["employment_degree"],
          "salary_type": data["salary_type"],
          "monthly_salary": data["monthly_salary"],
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
  return js_json({"data": json_row(updated.rows[0])})


@router.delete("/salary/runs/{run_id}/employees/{employee_id}", summary="Remove an employee from a draft salary run", response_model=None)
@with_route_context("salary.run.employee.delete", require_write=True)
async def delete_run_employee(ctx: RouteContext, run_id: str, employee_id: str) -> Response:
  result = await run_employees.remove_employee_from_run(ctx.session, company_id=ctx.company_id, salary_run_id=run_id, employee_id=employee_id)
  if not result["ok"]:
    return _registry_failure(result["code"])
  return JSONResponse({"data": {"deleted": True}})
