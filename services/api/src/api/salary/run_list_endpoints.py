"""The salary run collection (port of src/app/api/salary/runs/route.ts, salary.api.02):

GET  /salary/runs    the company's runs, newest period first, each with employee_count (?year= filters)
POST /salary/runs    one-click creation: every body field is optional and defaults server-side, so the dashboard
                     button can POST {}:
                       period       -> the month after the latest non-corrected run, else the current month
                       payment_date -> company_settings.salary_pay_day (default 25) in the period month
                       series       -> the per-source-type map entry for 'salary_payment'
                       deviation    -> company_settings.salary_deviation_period unless dates are passed
                     The run is seeded with every active employee (api.salary.create_run, shared with the MCP tool)
                     and calculated at once; a calculation failure is non-fatal (201 with calculation.ok false).
"""

from datetime import datetime
from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.bookkeeping.voucher_series_resolver import resolve_default_series_for_source
from api.common.api_schemas.salary import CreateSalaryRunWithDefaultsSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.documents.js_number import js_parse_int
from api.events.bus import event_bus
from api.events.types import SalaryRunCreated, event
from api.salary import create_run, run_calculation
from api.salary.deviation_period import SalaryDeviationPeriodError
from api.salary.next_run_period import next_run_period
from api.salary.payment_endpoints import js_json
from api.salary.router import router
from api.salary.rows import attempt, json_row, json_rows


def _now() -> datetime:
  """`new Date()` read with the local getters (the server's zone)."""
  return datetime.now()


def _one(result: Any) -> dict[str, Any] | None:
  """`.maybeSingle()` data: the row, or null for no row and for an error."""
  return json_row(result.rows[0]) if result.error is None and len(result.rows) == 1 else None


@router.get("/salary/runs", summary="List salary runs", response_model=None)
@with_route_context("salary_run.list")
async def list_runs(request: Request, ctx: RouteContext) -> Response:
  # employee_count feeds the Anställda column on the Löner landing: PostgREST's embedded count,
  # `employee_count:salary_run_employees(count)`, an array with one {count} object.
  sql = """
    SELECT to_jsonb(r) || jsonb_build_object(
      'employee_count', jsonb_build_array(jsonb_build_object('count', (SELECT count(*) FROM salary_run_employees sre WHERE sre.salary_run_id = r.id)))
    ) AS row
    FROM salary_runs r WHERE r.company_id = :c
  """
  params: dict[str, Any] = {"c": ctx.company_id}
  year = request.query_params.get("year")
  if year:
    # `.eq('period_year', parseInt(year))`: a NaN reached Postgres as the text 'NaN' and was refused as an integer.
    parsed = js_parse_int(year)
    sql += " AND r.period_year = CAST(CAST(:y AS text) AS integer)"
    params["y"] = "NaN" if parsed is None else str(parsed)
  result = await attempt(ctx.session, sql + " ORDER BY r.period_year DESC, r.period_month DESC", params)
  if result.error is not None:
    ctx.log.error("salary run list failed", error=str(result.error))
    return error_response(result.error, ctx.log, request_id=ctx.request_id)
  return js_json({"data": [r["row"] for r in json_rows(result)]})


@router.post("/salary/runs", summary="Create a salary run with defaults", response_model=None)
@with_route_context("salary_run.create", require_write=True)
async def create_run_route(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateSalaryRunWithDefaultsSchema, log=ctx.log, operation="salary_run.create"))
  except ValidationFailed as failed:
    return failed.response

  # Settings drive the defaults; a missing row (a fresh company) is tolerated.
  settings = _one(
    await attempt(
      ctx.session, "SELECT salary_pay_day, default_voucher_series_per_source_type FROM company_settings WHERE company_id = :c", {"c": ctx.company_id}
    )
  )

  period_year = body.get("period_year")
  period_month = body.get("period_month")
  if not period_year or not period_month:
    latest = _one(
      await attempt(
        ctx.session,
        "SELECT period_year, period_month FROM salary_runs WHERE company_id = :c AND status <> 'corrected' "
        + "ORDER BY period_year DESC, period_month DESC LIMIT 1",
        {"c": ctx.company_id},
      )
    )
    # One rule, shared with the Löner page's button, which names the month a click creates.
    following = next_run_period([latest] if latest else [], _now())
    period_year = following["period_year"]
    period_month = following["period_month"]

  # salary_pay_day is 1-28 by CHECK, so the date exists in every month.
  pay_day = settings.get("salary_pay_day") if settings else None
  pay_day = 25 if pay_day is None else pay_day
  payment_date = body.get("payment_date") or f"{period_year}-{period_month:02d}-{int(pay_day):02d}"
  voucher_series = body.get("voucher_series") or resolve_default_series_for_source(settings, "salary_payment")

  # Corrected runs coexist with their correction in the same period (the unique index is partial), so they are
  # excluded; the lookup tolerates several rows, as .maybeSingle() after .limit(1) did.
  existing = _one(
    await attempt(
      ctx.session,
      "SELECT id FROM salary_runs WHERE company_id = :c AND period_year = :y AND period_month = :m AND status <> 'corrected' LIMIT 1",
      {"c": ctx.company_id, "y": period_year, "m": period_month},
    )
  )
  if existing:
    return error_response_from_code(
      "CONFLICT",
      ctx.log,
      request_id=ctx.request_id,
      details={"reason": "salary_run_exists_for_period", "existingId": existing["id"], "periodYear": period_year, "periodMonth": period_month},
    )

  try:
    created = await create_run.create_salary_run_with_employees(
      ctx.session,
      ctx.company_id,
      ctx.user.id,
      period_year=period_year,
      period_month=period_month,
      payment_date=payment_date,
      voucher_series=voucher_series,
      notes=body.get("notes"),
      deviation_period_start=body.get("deviation_period_start"),
      deviation_period_end=body.get("deviation_period_end"),
    )
  except SalaryDeviationPeriodError as err:
    return error_response_from_code(err.code, ctx.log, request_id=ctx.request_id, details=err.details)
  except Exception as err:
    # A race with a concurrent create: the lib raises SalaryRunExistsError (matched by name, as the TS did) naming
    # the winner; the message test covers older shapes.
    exists = err if getattr(err, "name", None) == "SalaryRunExistsError" else None
    if exists is not None or "already exists" in str(err):
      details: dict[str, Any] = {"reason": "salary_run_exists_for_period", "periodYear": period_year, "periodMonth": period_month}
      existing_id = getattr(exists, "existing_id", None)
      if existing_id:
        details |= {"existingId": existing_id, "existingStatus": getattr(exists, "existing_status", None)}
      return error_response_from_code("CONFLICT", ctx.log, request_id=ctx.request_id, details=details)
    ctx.log.error("salary run create failed", error=str(err))
    return error_response_from_code(
      "SALARY_RUN_CREATE_FAILED", ctx.log, request_id=ctx.request_id, details={"reason": get_error_message(err, context="salary")}
    )

  run = created.run
  # Chain the calculation so the run lands review-ready. An empty roster is valid (nolldeklaration). A failure is
  # non-fatal: the draft exists and the run page shows Beräkna as the pending step.
  calc = await run_calculation.run_salary_calculation(ctx.session, company_id=ctx.company_id, salary_run_id=run["id"], log=ctx.log, request_id=ctx.request_id)
  if calc.ok:
    calculation: dict[str, Any] = {"ok": True, "warnings": calc.warnings}
    run = calc.run or run
  else:
    calculation = {"ok": False, "code": calc.code}
    ctx.log.warning("chained salary calculation failed", code=calc.code)

  await event_bus.emit(
    event(
      SalaryRunCreated(
        salary_run_id=run["id"], period_year=period_year, period_month=period_month, user_id=str(ctx.user.id), company_id=str(ctx.company_id)
      )
    ),
    session=ctx.session,
  )
  return js_json({"data": run, "employee_count": created.employee_count, "calculation": calculation}, status_code=201)
