"""Salary run routes (ports of src/app/api/salary/runs/[id]/{route,review,paid}.ts, salary.api.01):

GET    /salary/runs/{id}            the run with its employees (masked), line items, previous booked run, the
                                    correction that replaced it and the payslip delivery summary
PATCH  /salary/runs/{id}            payment_date / voucher_series / notes of a draft
DELETE /salary/runs/{id}            delete a draft (a booked run is storno-reversed instead)
POST   /salary/runs/{id}/review     draft -> review, with F-skatt warnings
POST   /salary/runs/{id}/paid       approved -> paid
POST   /salary/runs/{id}/lines      add a manual payslip line (lines/route.ts)
PATCH  /salary/runs/{id}/lines/{line_id}, DELETE the same: edit or remove a manual line (lines/[lineId]/route.ts)
"""

from decimal import Decimal
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.accounts.ops import LedgerOperationContext
from api.agent import service as operations
from api.common.api_schemas.salary import CreateSalaryLineItemSchema, UpdateSalaryLineItemSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.sparse_patch import sparse_patch_body
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.companies.org_number import company_redovisare
from api.money import from_double, to_double
from api.salary import payslip_lines, run_status_recall
from api.salary.calculation_state import roster_rows_without_calculation, run_calculation_state
from api.salary.delete_run import delete_draft_salary_run
from api.salary.mark_paid import mark_salary_run_paid
from api.salary.payment_endpoints import payment_date_ahead_confirmed
from api.salary.personnummer import mask_employee_for_response
from api.salary.router import router
from api.salary.rows import attempt, json_row, json_rows, update_returning
from api.salary.update_run import update_draft_salary_run

RUN_NOT_FOUND = "Lönekörning hittades inte"
NOT_DRAFT = "Lönekörningen måste vara i utkaststatus"

_RUN_ID = {"run_id": "SALARY_RUN_NOT_FOUND"}
_RUN_LINE = {**_RUN_ID, "line_id": "SALARY_LINE_NOT_FOUND"}


def _error(message: Any, status: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status)


async def _run_employees_with_embeds(ctx: RouteContext, run_id: str) -> Any:
  """`salary_run_employees.select('*, employee:employees(id, first_name, last_name, personnummer, employment_type,
  default_dimensions, f_skatt_status, salary_type, monthly_salary, hourly_rate, employment_degree, fora_fok_id),
  line_items:salary_line_items(*)')` ordered by created_at."""
  return await attempt(
    ctx.session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT jsonb_build_object('id', e.id, 'first_name', e.first_name, 'last_name', e.last_name,
                       'personnummer', e.personnummer, 'employment_type', e.employment_type, 'default_dimensions', e.default_dimensions,
                       'f_skatt_status', e.f_skatt_status, 'salary_type', e.salary_type, 'monthly_salary', e.monthly_salary,
                       'hourly_rate', e.hourly_rate, 'employment_degree', e.employment_degree, 'fora_fok_id', e.fora_fok_id)
                     FROM employees e WHERE e.id = sre.employee_id),
        'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.sort_order, li.created_at, li.id)
                                FROM salary_line_items li WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
      ) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c
      ORDER BY sre.created_at
    """,
    {"id": run_id, "c": ctx.company_id},
  )


@router.get("/salary/runs/{run_id}", summary="One salary run with its employees", response_model=None)
@with_route_context("salary.runs.get", uuid_params=_RUN_ID)
async def get_run(ctx: RouteContext, run_id: str) -> Response:
  found = await attempt(
    ctx.session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": ctx.company_id}
  )
  if found.error is not None or len(found.rows) != 1:
    return _error(RUN_NOT_FOUND, 404)
  run = json_row(found.rows[0])

  employees_result = await _run_employees_with_embeds(ctx, run_id)
  # Skatteverket's arbetsgivare id for the AGI. A number that does not convert leaves the page without one, logged: the
  # AGI answers that itself.
  arbetsgivare: str | None = None
  try:
    arbetsgivare = await company_redovisare(ctx.session, ctx.company_id)
  except Exception as err:
    ctx.log.warning("arbetsgivare id unavailable", error=str(err))

  previous_run: dict[str, Any] | None = None
  prev = await attempt(
    ctx.session,
    "SELECT id, period_year, period_month FROM salary_runs WHERE company_id = :c AND status = 'booked' "
    + "AND (period_year < :y OR (period_year = :y AND period_month < :m)) ORDER BY period_year DESC, period_month DESC LIMIT 1",
    {"c": ctx.company_id, "y": run["period_year"], "m": run["period_month"]},
  )
  if prev.error is None and prev.rows:
    prev_run = json_row(prev.rows[0])
    prev_employees = await attempt(
      ctx.session,
      "SELECT employee_id, gross_salary, tax_withheld, tax_withheld_override, net_salary FROM salary_run_employees "
      + "WHERE salary_run_id = :r AND company_id = :c",
      {"r": prev.rows[0]["id"], "c": ctx.company_id},
    )
    by_employee: dict[str, Any] = {}
    for row in json_rows(prev_employees) if prev_employees.error is None else []:
      eff_tax = row["tax_withheld_override"] if row["tax_withheld_override"] is not None else row["tax_withheld"]
      # `row.net_salary + (row.tax_withheld - effTax)` in the TS's doubles, handed out as that double's Decimal.
      net = from_double(to_double(row["net_salary"]) + (to_double(row["tax_withheld"]) - to_double(eff_tax)))
      by_employee[row["employee_id"]] = {"gross": row["gross_salary"], "tax": eff_tax, "net": net}
    previous_run = {"id": prev_run["id"], "period_year": prev_run["period_year"], "period_month": prev_run["period_month"], "by_employee": by_employee}

  corrected_by_run_id: str | None = None
  if run["status"] == "corrected":
    correction = await attempt(
      ctx.session,
      "SELECT id FROM salary_runs WHERE company_id = :c AND corrects_run_id = CAST(CAST(:id AS text) AS uuid) LIMIT 1",
      {"c": ctx.company_id, "id": run_id},
    )
    if correction.error is None and correction.rows:
      corrected_by_run_id = str(correction.rows[0]["id"])

  deliveries = await attempt(
    ctx.session,
    "SELECT employee_id, status, sent_at FROM salary_payslip_deliveries WHERE salary_run_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c "
    + "ORDER BY sent_at DESC",
    {"id": run_id, "c": ctx.company_id},
  )

  if employees_result.error is not None:
    return _error(f"Kunde inte läsa anställda för lönekörningen: {get_error_message(employees_result.error)}", 500)

  delivery_rows = json_rows(deliveries) if deliveries.error is None else []
  latest_by_employee: dict[str, str] = {}
  for d in delivery_rows:
    latest_by_employee.setdefault(d["employee_id"], d["status"])
  summary = {"sent": 0, "failed": 0, "skipped": 0, "last_sent_at": delivery_rows[0]["sent_at"] if delivery_rows else None}
  for status in latest_by_employee.values():
    if status in ("sent", "delivered"):
      summary["sent"] += 1
    elif status == "skipped":
      summary["skipped"] += 1
    else:
      summary["failed"] += 1

  employees = []
  for raw in employees_result.rows:
    emp = _jsonb_row(raw["row"])
    employees.append({**emp, "employee": mask_employee_for_response(emp["employee"]) if emp.get("employee") else None})

  return JSONResponse(
    jsonable_encoder(
      {
        "data": {
          **run,
          "arbetsgivare": arbetsgivare,
          "previous_run": previous_run,
          "corrected_by_run_id": corrected_by_run_id,
          "payslip_deliveries_summary": summary,
          "employees": employees,
        }
      },
      custom_encoder={Decimal: lambda d: _num(float(d))},
    )
  )


def _num(value: Any) -> Any:
  if isinstance(value, float) and value.is_integer():
    return int(value)
  return value


def _jsonb_row(value: Any) -> dict[str, Any]:
  """A jsonb row built in SQL: to_jsonb keeps numerics as JSON numbers and timestamps in Postgres' JSON text, the
  shape PostgREST's embedding returned."""
  return value if isinstance(value, dict) else json_parse(value)


@router.patch("/salary/runs/{run_id}", summary="Update a draft salary run", response_model=None)
@with_route_context("salary.runs.update", require_write=True, uuid_params=_RUN_ID)
async def update_run(request: Request, ctx: RouteContext, run_id: str) -> Response:
  try:
    body = json_parse(await request.body())
  except ValueError:
    body = None
  if not isinstance(body, dict):
    return _error("Ogiltig förfrågan", 400)
  # Only these three fields reach the service, which holds the value rules, the draft-only guard, the optimistic lock
  # and the calculation clear, shared with the v1 PATCH and the MCP update tool.
  patch = {field: body[field] for field in ("payment_date", "voucher_series", "notes") if field in body}
  result = await update_draft_salary_run(ctx.session, company_id=ctx.company_id, salary_run_id=run_id, patch=patch, columns="*")
  if result["ok"]:
    return JSONResponse({"data": result["data"]["row"]})
  details = result.get("details")
  if result["code"] == "INTERNAL_ERROR":
    ctx.log.error("salary run update failed", error=(details or {}).get("message"), salaryRunId=run_id)
    return _error("Lönekörningen kunde inte uppdateras", 500)
  message_sv = (details or {}).get("message_sv")
  return error_response_from_code(
    result["code"],
    ctx.log,
    request_id=ctx.request_id,
    details=UNDEFINED if details is None else details,
    message_sv=message_sv,
    message_en=details["message"] if details and message_sv else None,
  )


@router.delete("/salary/runs/{run_id}", summary="Delete a draft salary run", response_model=None)
@with_route_context("salary.runs.delete", require_write=True, uuid_params=_RUN_ID)
async def delete_run(ctx: RouteContext, run_id: str) -> Response:
  result = await delete_draft_salary_run(ctx.session, company_id=ctx.company_id, salary_run_id=run_id)
  if result["ok"]:
    return JSONResponse({"data": {"id": run_id, "deleted": True}})
  match result["code"]:
    case "SALARY_RUN_NOT_FOUND":
      return _error(RUN_NOT_FOUND, 404)
    case "DB_ERROR":
      return _error(get_error_message(result["error"]), 500)
    case _:
      # Not a draft, or it left draft (or got a verifikat) after the check.
      return _error("Bara utkast kan raderas. En bokförd lönekörning måste vändas (storno).", 400)


@router.post("/salary/runs/{run_id}/review", summary="Send a draft run to review", response_model=None)
@with_route_context("salary.run.review", require_write=True)
async def review_run(ctx: RouteContext, run_id: str) -> Response:
  """draft -> review (freeze the calculation). Only a run whose calculation is current is frozen (calculation_state,
  the rule the run page shows and the approve step enforces): a run in review cannot be calculated, so a stale one
  would be stuck there (crm#1001). An unverified F-skatt status is a warning, not a refusal."""
  scope = {"id": run_id, "c": ctx.company_id}
  drafts = await attempt(
    ctx.session,
    "SELECT id, status, calculation_params FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'draft'",
    scope,
  )
  if drafts.error is not None or not drafts.rows:
    return _error(NOT_DRAFT, 400)

  # The error was not read: a failed roster read is an empty roster.
  roster_result = await attempt(
    ctx.session,
    "SELECT sre.employee_id::text AS employee_id, sre.calculation_breakdown, e.first_name, e.last_name, e.f_skatt_status "
    + "FROM salary_run_employees sre LEFT JOIN employees e ON e.id = sre.employee_id "
    + "WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c ORDER BY sre.created_at, sre.ctid",
    scope,
  )
  roster = [dict(r) for r in roster_result.rows] if roster_result.error is None else []

  state = run_calculation_state(drafts.rows[0], roster)
  if state == "not_calculated":
    return error_response_from_code(
      "SALARY_RUN_NOT_CALCULATED",
      ctx.log,
      request_id=ctx.request_id,
      message_sv="Lönekörningen är inte beräknad: beräkna den innan den skickas till granskning.",
      message_en="The run has not been calculated: calculate it before sending it for review.",
    )
  if state == "stale":
    names = [f"{r['first_name'] or ''} {r['last_name'] or ''}".strip() or r["employee_id"] for r in roster_rows_without_calculation(roster)]
    listed = ", ".join(names)
    return error_response_from_code(
      "SALARY_RUN_NOT_CALCULATED",
      ctx.log,
      request_id=ctx.request_id,
      message_sv=f"Beräkningen är inte aktuell för {listed}: beräkna om lönekörningen innan den skickas till granskning.",
      message_en=f"The calculation is out of date for {listed}: recalculate the run before sending it for review.",
      details={"employees": names},
    )

  warnings = [
    f"{r['first_name']} {r['last_name']}: F-skatt ej verifierad: 30% skatteavdrag och fulla avgifter tillämpas (f-skatt.md)"
    for r in roster
    if r["f_skatt_status"] == "not_verified"
  ]
  # Optimistic lock on status='draft': a concurrent step that advanced the run since the read fails this write.
  updated = await update_returning(ctx.session, "salary_runs", {"status": "review"}, {"id": run_id, "company_id": ctx.company_id, "status": "draft"})
  if updated.error is not None or len(updated.rows) != 1:
    return _error(NOT_DRAFT, 400)
  body: dict[str, Any] = {"data": json_rows(updated)[0]}
  if warnings:
    body["warnings"] = warnings
  return JSONResponse(body)


def _line_failure(result: dict[str, Any]) -> JSONResponse:
  """A line rule names its own Swedish reason (details.message); the registry text alone only says the request was
  invalid."""
  code = result["code"]
  entry = get_error_entry(code)
  reason = (result.get("details") or {}).get("message")
  fallback = entry.message_sv if entry is not None else "Något gick fel"
  return JSONResponse({"error": reason if isinstance(reason, str) else fallback, "code": code}, status_code=entry.http_status if entry is not None else 500)


@router.post("/salary/runs/{run_id}/lines", summary="Add a manual payslip line", response_model=None)
@with_route_context("salary.run.line.create", require_write=True)
async def create_line(request: Request, ctx: RouteContext, run_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateSalaryLineItemSchema, log=ctx.log, operation="salary.run.line.create"))
  except ValidationFailed as failed:
    return failed.response
  sre_id = body.pop("salary_run_employee_id")
  result = await payslip_lines.create_payslip_line(
    ctx.session, company_id=ctx.company_id, salary_run_id=run_id, target={"salaryRunEmployeeId": sre_id}, body=body
  )
  if not result["ok"]:
    return _line_failure(result)
  return JSONResponse({"data": result["data"]}, status_code=201)


@router.patch("/salary/runs/{run_id}/lines/{line_id}", summary="Update a manual payslip line", response_model=None)
@with_route_context("salary.run.line.update", require_write=True, uuid_params=_RUN_LINE)
async def update_line(request: Request, ctx: RouteContext, run_id: str, line_id: str) -> Response:
  try:
    patch = await validate_body(request, sparse_patch_body(UpdateSalaryLineItemSchema), log=ctx.log, operation="salary.run.line.update")
  except ValidationFailed as failed:
    return failed.response
  if not patch:
    return _error("Inget att uppdatera", 400)
  result = await payslip_lines.update_payslip_line(ctx.session, company_id=ctx.company_id, salary_run_id=run_id, line_id=line_id, patch=patch)
  if not result["ok"]:
    return _line_failure(result)
  return JSONResponse({"data": result["data"]})


@router.delete("/salary/runs/{run_id}/lines/{line_id}", summary="Delete a manual payslip line", response_model=None)
@with_route_context("salary.run.line.delete", require_write=True, uuid_params=_RUN_LINE)
async def delete_line(ctx: RouteContext, run_id: str, line_id: str) -> Response:
  result = await payslip_lines.delete_payslip_line(ctx.session, company_id=ctx.company_id, salary_run_id=run_id, line_id=line_id)
  if not result["ok"]:
    return _line_failure({"code": result["code"]})
  return JSONResponse({"data": {"deleted": True}})


def _operation_context(ctx: RouteContext) -> LedgerOperationContext:
  return LedgerOperationContext(session=ctx.session, company_id=ctx.company_id, log=ctx.log, user_id=ctx.user.id)


@router.post("/salary/runs/{run_id}/revert", summary="Send a run in review back to draft", response_model=None)
@with_route_context("salary.run.revert", require_write=True)
async def revert_run(ctx: RouteContext, run_id: str) -> Response:
  outcome = await run_status_recall.revert_salary_run_to_draft(_operation_context(ctx), run_id)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data["run"]})


@router.post("/salary/runs/{run_id}/unapprove", summary="Recall the approval of a run", response_model=None)
@with_route_context("salary.run.unapprove", require_write=True)
async def unapprove_run(ctx: RouteContext, run_id: str) -> Response:
  outcome = await run_status_recall.unapprove_salary_run(_operation_context(ctx), run_id)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data["run"]})


@router.post("/salary/runs/{run_id}/paid", summary="Mark an approved run as paid", response_model=None)
@with_route_context("salary.run.paid", require_write=True)
async def mark_run_paid(request: Request, ctx: RouteContext, run_id: str) -> Response:
  """approved -> paid over api.salary.mark_paid. The optional body `{ confirm_payment_date_ahead: true }` is the run
  page's answer to "Har lönen redan betalats ut?" when the payment date has not come yet (crm#1216)."""
  outcome = await mark_salary_run_paid(
    ctx.session, company_id=ctx.company_id, salary_run_id=run_id, confirm_payment_date_ahead=await payment_date_ahead_confirmed(request)
  )
  if not outcome["ok"]:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": outcome["data"]})
