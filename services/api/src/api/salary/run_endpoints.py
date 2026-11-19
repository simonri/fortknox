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

import re
from datetime import UTC, datetime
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
from api.common.js_json import json_parse
from api.common.observability.redact import iso_string
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.sparse_patch import sparse_patch_body
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.money import from_double, to_double
from api.salary import payslip_lines, run_status_recall
from api.salary.personnummer import mask_employee_for_response
from api.salary.router import router
from api.salary.rows import attempt, json_row, json_rows, update_returning
from api.skatteverket import service as skatteverket

RUN_NOT_FOUND = "Lönekörning hittades inte"
ONLY_DRAFTS = "Kan bara redigera utkast"

_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SERIES = re.compile(r"[A-Z]")


def _error(message: Any, status: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status)


async def _run_employees_with_embeds(ctx: RouteContext, run_id: str) -> Any:
  """`salary_run_employees.select('*, employee:employees(id, first_name, last_name, personnummer, employment_type,
  default_dimensions), line_items:salary_line_items(*)')` ordered by created_at."""
  return await attempt(
    ctx.session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT jsonb_build_object('id', e.id, 'first_name', e.first_name, 'last_name', e.last_name,
                       'personnummer', e.personnummer, 'employment_type', e.employment_type, 'default_dimensions', e.default_dimensions)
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
@with_route_context("salary.runs.get")
async def get_run(ctx: RouteContext, run_id: str) -> Response:
  found = await attempt(
    ctx.session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": ctx.company_id}
  )
  if found.error is not None or len(found.rows) != 1:
    return _error(RUN_NOT_FOUND, 404)
  run = json_row(found.rows[0])

  employees_result = await _run_employees_with_embeds(ctx, run_id)
  settings_result = await attempt(ctx.session, "SELECT org_number, entity_type FROM company_settings WHERE company_id = :c", {"c": ctx.company_id})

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

  settings = json_row(settings_result.rows[0]) if settings_result.error is None and settings_result.rows else None
  arbetsgivare: str | None = None
  if settings and settings.get("org_number") and settings.get("entity_type"):
    try:
      arbetsgivare = skatteverket.format_redovisare(settings["org_number"], settings["entity_type"])
    except PortStub:
      raise
    except Exception:
      arbetsgivare = None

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
@with_route_context("salary.runs.update", require_write=True)
async def update_run(request: Request, ctx: RouteContext, run_id: str) -> Response:
  found = await attempt(
    ctx.session,
    "SELECT id, status, payment_date, period_year, period_month FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": run_id, "c": ctx.company_id},
  )
  if found.error is not None or len(found.rows) != 1:
    return _error(RUN_NOT_FOUND, 404)
  if found.rows[0]["status"] != "draft":
    return _error(ONLY_DRAFTS, 400)

  # request.json() throwing on a malformed body: the wrapper's generic envelope, as in the TS.
  body = json_parse(await request.body())
  if not isinstance(body, dict):
    return _error("Ogiltig förfrågan", 400)
  updates = {field: body[field] for field in ("payment_date", "voucher_series", "notes") if field in body}
  if "payment_date" in updates and (not isinstance(updates["payment_date"], str) or not _ISO_DATE.fullmatch(updates["payment_date"])):
    return _error("Ogiltigt datum (ÅÅÅÅ-MM-DD)", 400)
  if "voucher_series" in updates and (not isinstance(updates["voucher_series"], str) or not _SERIES.fullmatch(updates["voucher_series"])):
    return _error("Verifikationsserie måste vara en bokstav A-Z", 400)
  notes = updates.get("notes")
  if "notes" in updates and notes is not None and (not isinstance(notes, str) or len(notes.encode("utf-16-le")) // 2 > 2000):
    return _error("Anteckningen får vara högst 2000 tecken", 400)

  updated = await update_returning(ctx.session, "salary_runs", updates, {"id": run_id, "company_id": ctx.company_id, "status": "draft"})
  if updated.error is not None:
    return _error(get_error_message(updated.error), 500)
  if not updated.rows:
    return _error(ONLY_DRAFTS, 400)

  if "payment_date" in updates:
    # A changed payment date changes the tax table year and the payment-date rules: the calculations are stale.
    cleared = await attempt(
      ctx.session,
      "UPDATE salary_run_employees SET calculation_breakdown = NULL WHERE salary_run_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
      {"id": run_id, "c": ctx.company_id},
    )
    if cleared.error is not None:
      return _error(get_error_message(cleared.error), 500)

  return JSONResponse({"data": json_rows(updated)[0]})


@router.delete("/salary/runs/{run_id}", summary="Delete a draft salary run", response_model=None)
@with_route_context("salary.runs.delete", require_write=True)
async def delete_run(ctx: RouteContext, run_id: str) -> Response:
  found = await attempt(
    ctx.session, "SELECT id, status FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": ctx.company_id}
  )
  if found.error is not None or len(found.rows) != 1:
    return _error(RUN_NOT_FOUND, 404)
  if found.rows[0]["status"] != "draft":
    return _error("Bara utkast kan raderas. En bokförd lönekörning måste vändas (storno).", 400)
  deleted = await attempt(
    ctx.session, "DELETE FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": ctx.company_id}
  )
  if deleted.error is not None:
    return _error(get_error_message(deleted.error), 500)
  return JSONResponse({"data": {"id": run_id, "deleted": True}})


@router.post("/salary/runs/{run_id}/review", summary="Send a draft run to review", response_model=None)
@with_route_context("salary.run.review", require_write=True)
async def review_run(ctx: RouteContext, run_id: str) -> Response:
  # The TS read relied on RLS for the company; here the read is scoped explicitly (PLAN §4.2). The error was not read.
  employees = await attempt(
    ctx.session,
    "SELECT e.first_name, e.last_name, e.f_skatt_status FROM salary_run_employees sre LEFT JOIN employees e ON e.id = sre.employee_id "
    + "WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c",
    {"id": run_id, "c": ctx.company_id},
  )
  warnings = [
    f"{emp['first_name']} {emp['last_name']}: F-skatt ej verifierad: 30% skatteavdrag och fulla avgifter tillämpas (f-skatt.md)"
    for emp in (employees.rows if employees.error is None else [])
    if emp.get("f_skatt_status") == "not_verified"
  ]
  updated = await update_returning(ctx.session, "salary_runs", {"status": "review"}, {"id": run_id, "company_id": ctx.company_id, "status": "draft"})
  if updated.error is not None or len(updated.rows) != 1:
    return _error("Lönekörningen måste vara i utkaststatus", 400)
  body: dict[str, Any] = {"data": json_rows(updated)[0]}
  if warnings:
    body["warnings"] = warnings
  return JSONResponse(body)


def _registry_failure(code: str) -> JSONResponse:
  entry = get_error_entry(code)
  return JSONResponse(
    {"error": entry.message_sv if entry is not None else "Något gick fel", "code": code}, status_code=entry.http_status if entry is not None else 500
  )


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
    return _registry_failure(result["code"])
  return JSONResponse({"data": result["data"]}, status_code=201)


@router.patch("/salary/runs/{run_id}/lines/{line_id}", summary="Update a manual payslip line", response_model=None)
@with_route_context("salary.run.line.update", require_write=True)
async def update_line(request: Request, ctx: RouteContext, run_id: str, line_id: str) -> Response:
  try:
    patch = await validate_body(request, sparse_patch_body(UpdateSalaryLineItemSchema), log=ctx.log, operation="salary.run.line.update")
  except ValidationFailed as failed:
    return failed.response
  if not patch:
    return _error("Inget att uppdatera", 400)
  result = await payslip_lines.update_payslip_line(ctx.session, company_id=ctx.company_id, salary_run_id=run_id, line_id=line_id, patch=patch)
  if not result["ok"]:
    return _registry_failure(result["code"])
  return JSONResponse({"data": result["data"]})


@router.delete("/salary/runs/{run_id}/lines/{line_id}", summary="Delete a manual payslip line", response_model=None)
@with_route_context("salary.run.line.delete", require_write=True)
async def delete_line(ctx: RouteContext, run_id: str, line_id: str) -> Response:
  result = await payslip_lines.delete_payslip_line(ctx.session, company_id=ctx.company_id, salary_run_id=run_id, line_id=line_id)
  if not result["ok"]:
    return _registry_failure(result["code"])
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
async def mark_run_paid(ctx: RouteContext, run_id: str) -> Response:
  updated = await update_returning(
    ctx.session,
    "salary_runs",
    {"status": "paid", "paid_at": iso_string(datetime.now(UTC))},
    {"id": run_id, "company_id": ctx.company_id, "status": "approved"},
  )
  if updated.error is not None or len(updated.rows) != 1:
    return _error("Lönekörningen måste vara godkänd", 400)
  return JSONResponse({"data": json_rows(updated)[0]})
