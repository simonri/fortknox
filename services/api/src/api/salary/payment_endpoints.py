"""The salary payment-file routes (ports of src/app/api/salary/runs/[id]/payment/{pain001,bg-lb,bank-list,bank-list/pdf}
/route.ts): the downloads keep the dashboard's legacy `{ error }` envelope, the bank list answers structured errors.
Loading, preconditions and the payment_file_* stamp live in api.salary.payment.build_payment_file."""

from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.content_disposition import content_disposition
from api.common.js_json import js_stringify, json_parse, to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.salary.payment.bank_list import (
  SalaryBankListQuery,
  build_salary_bank_list,
  render_bank_list_pdf,
  salary_bank_list_error_response,
  salary_bank_list_file_name,
)
from api.salary.payment.build_payment_file import build_salary_payment_file, node_buffer
from api.salary.router import router

# The settings overview shows a bankgiro from the Bolagsverket snapshot, which is display data only; point at the
# field the LB route reads.
BANKGIRO_MISSING_MESSAGE = "Företagets bankgironummer är inte ifyllt. Fyll i det under Inställningar → Fakturering för att skapa Bankgirot LB-fil."
SETTINGS_MISSING_MESSAGE = "Företagsinställningar saknas"


def js_json(body: Any, status_code: int = 200) -> Response:
  """NextResponse.json: the body as JSON.stringify wrote it (a Decimal is a JS number, 20000 not 20000.0)."""
  return Response(js_stringify(to_js_value(body)), status_code=status_code, media_type="application/json")


async def payment_date_ahead_confirmed(request: Request) -> bool:
  """The paid and book routes' optional body `{ confirm_payment_date_ahead: true }`: anything but a literal true, and
  a body that is not JSON, is no confirmation."""
  try:
    body = json_parse(await request.body())
  except (ValueError, RecursionError):
    return False
  return isinstance(body, dict) and body.get("confirm_payment_date_ahead") is True


def _error(message: str, status: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status)


def _common_refusal(result: dict[str, Any]) -> JSONResponse | None:
  code = result["code"]
  if code == "RUN_NOT_FOUND":
    return _error("Lönekörning hittades inte", 404)
  if code == "RUN_NOT_READY":
    return _error("Betalfil kan bara genereras efter godkännande", 400)
  if code == "COMPANY_NOT_FOUND":
    return _error("Företag hittades inte", 404)
  if code == "NO_EMPLOYEES":
    return _error("Inga anställda i lönekörningen", 400)
  if code == "EMPLOYEE_BANK_MISSING":
    return _error(f"{result['details']['employee_count']} anställd(a) saknar bankkontouppgifter", 400)
  if code in ("EMPLOYEE_BANK_INVALID", "GENERATOR_FAILED"):
    # Names every affected employee and the fix; never an account number.
    return _error(result["details"]["message"], 400)
  if code == "ARCHIVE_FAILED":
    # The file is räkenskapsinformation: never handed out unarchived.
    return _error("Betalfilen kunde inte arkiveras och lämnades därför inte ut. Försök igen.", 500)
  return None


def _bg_lb_error(result: dict[str, Any]) -> JSONResponse:
  common = _common_refusal(result)
  if common is not None:
    return common
  code = result["code"]
  if code == "BANKGIRO_MISSING":
    return _error(BANKGIRO_MISSING_MESSAGE, 400)
  if code == "BANKGIRO_INVALID":
    return _error("Bankgironumret i företagsinställningar är ogiltigt (felaktig kontrollsiffra).", 400)
  if code == "DB_ERROR":
    # A failed read used to look like a missing row; keep that mapping.
    stage = result.get("stage")
    if stage == "run":
      return _error("Lönekörning hittades inte", 404)
    if stage == "company":
      return _error("Företag hittades inte", 404)
    if stage == "settings":
      return _error(BANKGIRO_MISSING_MESSAGE, 400)
    return _error("Inga anställda i lönekörningen", 400)
  return _error("Betalfilen kunde inte skapas", 400)


def _pain001_error(result: dict[str, Any]) -> JSONResponse:
  common = _common_refusal(result)
  if common is not None:
    return common
  code = result["code"]
  if code == "SETTINGS_MISSING":
    return _error(SETTINGS_MISSING_MESSAGE, 400)
  if code == "IBAN_MISSING":
    return _error("Företagets IBAN saknas i företagsinställningar. Fyll i det under Inställningar → Fakturering för att skapa betalfil (ISO 20022).", 400)
  if code == "BIC_MISSING":
    return _error("Företagsbankens BIC saknas och kunde inte härledas. Fyll i BIC under Inställningar → Fakturering för att skapa betalfil.", 400)
  if code == "DB_ERROR":
    stage = result.get("stage")
    if stage == "run":
      return _error("Lönekörning hittades inte", 404)
    if stage == "company":
      return _error("Företag hittades inte", 404)
    if stage == "settings":
      return _error(SETTINGS_MISSING_MESSAGE, 400)
    return _error("Inga anställda i lönekörningen", 400)
  return _error("Betalfilen kunde inte skapas", 400)


@router.get("/salary/runs/{run_id}/payment/pain001", summary="Download the salary run's pain.001 payment file", response_model=None)
@with_route_context("salary.run.payment.pain001", require_write=True)
async def get_salary_pain001(ctx: RouteContext, run_id: str) -> Response:
  result = await build_salary_payment_file(ctx.session, company_id=ctx.company_id, run_id=run_id, user_id=ctx.user.id, file_format="pain001")
  if not result["ok"]:
    return _pain001_error(result)
  return Response(
    node_buffer(result["content"], "utf-8"),
    headers={"Content-Type": "application/xml; charset=utf-8", "Content-Disposition": f'attachment; filename="{result["filename"]}"'},
  )


@router.get("/salary/runs/{run_id}/payment/bg-lb", summary="Download the salary run's Bankgirot LB payment file", response_model=None)
@with_route_context("salary.run.payment.bg_lb", require_write=True)
async def get_salary_bg_lb(ctx: RouteContext, run_id: str) -> Response:
  result = await build_salary_payment_file(ctx.session, company_id=ctx.company_id, run_id=run_id, user_id=ctx.user.id, file_format="bg_lb")
  if not result["ok"]:
    return _bg_lb_error(result)
  # ISO 8859-1: the JS string re-encoded to Latin-1 bytes.
  return Response(
    node_buffer(result["content"], "iso-8859-1"),
    headers={"Content-Type": "text/plain; charset=iso-8859-1", "Content-Disposition": f'attachment; filename="{result["filename"]}"'},
  )


@router.get("/salary/runs/{run_id}/payment/bank-list", summary="The salary run's bank list (payments in the file)", response_model=None)
@with_route_context("salary.run.payment.bank_list")
async def get_salary_bank_list(request: Request, ctx: RouteContext, run_id: str) -> Response:
  try:
    query = validate_query(request.query_params, SalaryBankListQuery, log=ctx.log, operation="salary.run.payment.bank_list")
  except ValidationFailed as failed:
    return failed.response
  result = await build_salary_bank_list(ctx.session, company_id=ctx.company_id, run_id=run_id, user_id=ctx.user.id, file_format=query.format)
  if not result["ok"]:
    return salary_bank_list_error_response(result, ctx.log, ctx.request_id)
  return js_json({"data": result["list"]})


@router.get("/salary/runs/{run_id}/payment/bank-list/pdf", summary="The salary run's bank list as a PDF", response_model=None)
@with_route_context("salary.run.payment.bank_list.pdf")
async def get_salary_bank_list_pdf(request: Request, ctx: RouteContext, run_id: str) -> Response:
  try:
    query = validate_query(request.query_params, SalaryBankListQuery, log=ctx.log, operation="salary.run.payment.bank_list.pdf")
  except ValidationFailed as failed:
    return failed.response
  result = await build_salary_bank_list(ctx.session, company_id=ctx.company_id, run_id=run_id, user_id=ctx.user.id, file_format=query.format)
  if not result["ok"]:
    return salary_bank_list_error_response(result, ctx.log, ctx.request_id)
  now = datetime.now(UTC)
  generated_at = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
  pdf = await render_bank_list_pdf(result["list"], generated_at)
  return Response(
    pdf,
    headers={"Content-Type": "application/pdf", "Content-Disposition": content_disposition("inline", salary_bank_list_file_name(result["list"]))},
  )
