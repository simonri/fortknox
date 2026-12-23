"""The salary-run ledger routes: correct, book, preview and calculate (ports of src/app/api/salary/runs/[id]/
{correct,book,preview,calculate}/route.ts). Correct, preview and calculate keep the dashboard's legacy `{ error }`
messages and status codes; book answers the structured envelope."""

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.service import bookkeeping_error_response, is_bookkeeping_error
from api.bookkeeping.settlement_account import resolve_primary_bank_account
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.money import to_double
from api.salary.book_run import book_paid_salary_run
from api.salary.correct_run import correct_salary_run
from api.salary.payment_endpoints import js_json, payment_date_ahead_confirmed
from api.salary.posted_run_entries import PostedSalaryEntriesReadError, load_posted_salary_run_entries
from api.salary.router import router
from api.salary.rows import attempt, db_message, json_row, json_rows
from api.salary.run_calculation import run_salary_calculation
from api.salary.salary_entries import (
  SalaryRunPartiallyBookedError,
  build_salary_run_entry_lines,
  plan_run_vacation_remeasure,
  salary_run_data_from_rows,
  salary_run_description,
  vacation_voucher_description,
)
from api.salary.vacation_liability_method import run_remeasures_vacation_liability

NOT_BOOKED_MESSAGE = "Kan bara korrigera bokförda lönekörningar"
PERIOD_CONFLICT_MESSAGE = "Det finns redan en aktiv lönekörning för denna period. Ta bort den först."


@router.post("/salary/runs/{run_id}/correct", summary="Create a correction run for a booked salary run", response_model=None)
@with_route_context("salary.run.correct", require_write=True)
async def correct_run(ctx: RouteContext, run_id: str) -> Response:
  """Rättelse (BFL 5 kap 5 §): storno the original's entries, mark it corrected and create a draft correction run
  for the same period (lib: api.salary.correct_run)."""
  result = await correct_salary_run(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, run_id=run_id)
  if not result.ok:
    code = result.code
    if code in ("SALARY_RUN_NOT_FOUND", "SALARY_RUN_CORRECT_NOT_BOOKED"):
      return JSONResponse({"error": NOT_BOOKED_MESSAGE}, status_code=400)
    if code == "SALARY_RUN_ALREADY_CORRECTED":
      # An already-corrected run never passed the legacy status='booked' filter; only the insert conflict is a 409.
      if result.details.get("reason") == "status_corrected":
        return JSONResponse({"error": NOT_BOOKED_MESSAGE}, status_code=400)
      return JSONResponse({"error": PERIOD_CONFLICT_MESSAGE}, status_code=409)
    if code == "DB_ERROR":
      if result.stage == "load_run":
        return JSONResponse({"error": NOT_BOOKED_MESSAGE}, status_code=400)
      return JSONResponse({"error": get_error_message(result.error)}, status_code=500)
    # REVERSAL_FAILED
    typed = bookkeeping_error_response(result.error)
    if typed is not None:
      return typed
    return JSONResponse({"error": get_error_message(result.error, context="salary")}, status_code=500)

  for warning in result.warnings:
    ctx.log.warning("salary run correction warning", salaryRunId=run_id, message=warning)
  return js_json(
    {
      "data": result.correction_run,
      "message": "Korrigeringskörning skapad. Originalverifikationer har makulerats (storno). Redigera och beräkna om den nya körningen.",
      "reversed_entry_count": len(result.reversed_entry_ids),
    },
    201,
  )


@router.post("/salary/runs/{run_id}/book", summary="Book a paid salary run (creates its journal entries)", response_model=None)
@with_route_context("salary_run.book", require_write=True)
async def book_run(request: Request, ctx: RouteContext, run_id: str) -> Response:
  """paid -> booked (creates immutable journal entries). The core is api.salary.book_run, shared with the v1 :book verb
  and the book_salary_run pending-operation executor (MCP gnubok_book_salary_run). The optional body
  `{ confirm_payment_date_ahead: true }` is the Bokför dialog's confirmation of a payment date still ahead (crm#1216)."""
  confirmed = await payment_date_ahead_confirmed(request)
  op_log = ctx.log.bind(salaryRunId=run_id)
  try:
    result = await book_paid_salary_run(
      ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, salary_run_id=run_id, log=op_log, confirm_payment_date_ahead=confirmed
    )
    if not result["ok"]:
      if result.get("dbError") is not None:
        return error_response(result["dbError"], op_log, request_id=ctx.request_id)
      return error_response_from_code(result["code"], op_log, request_id=ctx.request_id, details=result.get("details", UNDEFINED))
    return js_json({"data": result["data"]["run"]})
  except Exception as err:
    if is_bookkeeping_error(err):
      return error_response(err, op_log, request_id=ctx.request_id)
    # Posted vouchers of the run that this booking would not post: the message names them, so the user knows which
    # ones to reverse.
    if isinstance(err, SalaryRunPartiallyBookedError):
      return error_response_from_code(err.code, op_log, request_id=ctx.request_id, details=err.details, message_sv=str(err), message_en=err.message_en)
    op_log.exception("salary booking failed")
    return error_response_from_code("SALARY_RUN_BOOK_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(err)})


@router.get("/salary/runs/{run_id}/preview", summary="Preview the journal entries booking the salary run would create", response_model=None)
@with_route_context("salary.run.preview")
async def preview_run(ctx: RouteContext, run_id: str) -> Response:
  """A booked or corrected run answers its ACTUAL posted verifikat; any other run the booking's own line builder
  (build_salary_run_entry_lines) with a balanced/difference check per entry."""
  run_result = await attempt(
    ctx.session, "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": run_id, "c": ctx.company_id}
  )
  run = json_row(run_result.rows[0]) if run_result.error is None and len(run_result.rows) == 1 else None
  if run is None:
    return JSONResponse({"error": "Lönekörning hittades inte"}, status_code=404)

  if run["status"] in ("booked", "corrected"):
    try:
      posted = await load_posted_salary_run_entries(ctx.session, ctx.company_id, run)
    except PostedSalaryEntriesReadError:
      # A failed lookup must not masquerade as "booked run with no vouchers".
      return JSONResponse({"error": "Kunde inte läsa lönekörningens bokförda verifikat"}, status_code=500)
    return js_json({"data": {"booked": True, **posted}})

  employees_result = await attempt(
    ctx.session,
    """
      SELECT to_jsonb(sre) || jsonb_build_object(
        'employee', (SELECT jsonb_build_object('employment_type', e.employment_type, 'default_dimensions', e.default_dimensions,
                     'personnel_category', e.personnel_category, 'f_skatt_status', e.f_skatt_status) FROM employees e WHERE e.id = sre.employee_id),
        'line_items', coalesce((SELECT jsonb_agg(to_jsonb(li) ORDER BY li.ctid) FROM salary_line_items li
                                WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb)
      ) AS row
      FROM salary_run_employees sre
      WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c
      ORDER BY sre.created_at, sre.ctid
    """,
    {"id": run_id, "c": ctx.company_id},
  )
  # A failed read must not masquerade as "run without employees".
  if employees_result.error is not None:
    ctx.log.error("salary run preview: roster read failed", salaryRunId=run_id, message=db_message(employees_result.error))
    return JSONResponse({"error": "Kunde inte läsa lönekörningens anställda"}, status_code=500)
  employees = [r["row"] for r in json_rows(employees_result)]
  # A run without employees is valid (the nolldeklaration month) and books nothing: the empty preview.
  if not employees:
    return js_json({"data": {"balanced": True, "salaryEntry": None, "avgifterEntry": None, "vacationEntry": None, "pensionEntry": None}})

  desc = salary_run_description(run)
  # Under 'remeasure' the vacation voucher is the semesterlöneskuld remeasurement the booking computes the same way, as
  # of the payment date with this run counted as booked.
  remeasure = run_remeasures_vacation_liability(run["calculation_params"])
  remeasure_lines = (await plan_run_vacation_remeasure(ctx.session, ctx.company_id, run))["lines"] if remeasure else None
  built = build_salary_run_entry_lines(
    salary_run_data_from_rows(run, employees), desc, await resolve_primary_bank_account(ctx.session, ctx.company_id, ctx.log), remeasure_lines
  )

  def to_entry(description: str, lines: list[dict[str, Any]]) -> dict[str, Any] | None:
    if all(to_double(li["debit_amount"]) == 0 and to_double(li["credit_amount"]) == 0 for li in lines):
      return None
    balance = line_balance(lines)
    return {"description": description, "lines": lines, "balanced": balance.balanced, "difference": balance.difference}

  entries = {
    "salaryEntry": to_entry(desc, built["salaryLines"]),
    "avgifterEntry": to_entry(f"{desc}: Arbetsgivaravgifter", built["avgifterLines"]),
    "vacationEntry": to_entry(vacation_voucher_description(desc, remeasure), built["vacationLines"]) if built["vacationLines"] else None,
    "pensionEntry": to_entry(f"{desc}: Pensionsavsättning", built["pensionLines"]),
  }
  return js_json({"data": {"balanced": all(e is None or e["balanced"] for e in entries.values()), **entries}})


@router.post("/salary/runs/{run_id}/calculate", summary="Calculate a draft salary run", response_model=None)
@with_route_context("salary_run.calculate", require_write=True)
async def calculate_run(ctx: RouteContext, run_id: str) -> Response:
  """Thin wrapper over api.salary.run_calculation (shared with the v1 calculate route): `{ data, warnings }` on
  success, the structured envelope on failure. The run stays a draft; the explicit /review verb freezes it."""
  result = await run_salary_calculation(ctx.session, company_id=ctx.company_id, salary_run_id=run_id, log=ctx.log, request_id=ctx.request_id)
  if not result.ok or result.code is not None:
    return error_response_from_code(
      result.code or "SALARY_RUN_CALCULATE_FAILED",
      ctx.log,
      request_id=ctx.request_id,
      details=UNDEFINED if result.details is None else result.details,
      status=result.status,
      message_sv=result.message_sv,
      message_en=result.message_en,
    )
  return js_json({"data": result.run, "warnings": result.warnings})
