"""The salary payment routes (ports of src/app/api/salary/runs/[id]/payment/{pain001,bg-lb,bank-list,bank-list/pdf,
pay-via-bank}/route.ts and src/app/api/salary/payment-account/route.ts): the downloads keep the dashboard's legacy
`{ error }` envelope, the others answer structured errors. Loading, preconditions and the payment_file_* stamp live in
api.salary.payment.build_payment_file."""

from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas._shared import Uuid
from api.common.api_schemas.salary import NewSalaryPaymentFileVersionSchema
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_json import js_stringify, json_parse, to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZBool, ZodModel, ZString, refine
from api.salary.payment import pay_via_bank
from api.salary.payment.bank_list import (
  SalaryBankListQuery,
  build_salary_bank_list,
  render_bank_list_pdf,
  salary_bank_list_error_response,
  salary_bank_list_file_name,
)
from api.salary.payment.build_payment_file import build_salary_payment_file, node_buffer
from api.salary.payment.in_bank_payment import SALARY_IN_BANK_PAYMENT_FILE_SV
from api.salary.payment.payable import CORRECTION_NOTHING_TO_PAY_SV
from api.salary.payment.payment_account import load_payment_file_account_view
from api.salary.router import router

# The settings overview shows a bankgiro from the Bolagsverket snapshot, which is display data only; point at the
# field the LB route reads.
BANKGIRO_MISSING_MESSAGE = "Företagets bankgironummer är inte ifyllt. Fyll i det under Inställningar → Fakturor för att skapa Bankgirot LB-fil."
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
  if code == "IN_BANK_PAYMENT":
    return _error(SALARY_IN_BANK_PAYMENT_FILE_SV, 409)
  if code == "NOTHING_TO_PAY":
    return _error(CORRECTION_NOTHING_TO_PAY_SV, 400)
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
  if code in ("IBAN_MISSING", "BIC_MISSING", "SWEDBANK_IDS_MISSING", "NORDEA_SIGNER_ID_MISSING", "NORDEA_AGREEMENT_ID_MISSING"):
    # Names the paying account, or the ids its bank requires, and where they are entered.
    return _error(result["details"]["message"], 400)
  if code == "NEW_VERSION_UNCONFIRMED":
    return _error("Bekräfta att den tidigare betalfilen inte har godkänts i banken innan du skapar en ny version.", 400)
  if code == "NEW_VERSION_UNSUPPORTED":
    return _error("Bara en ISO 20022-fil (pain.001) kan få en ny version.", 400)
  if code == "DB_ERROR":
    stage = result.get("stage")
    if stage == "run":
      return _error("Lönekörning hittades inte", 404)
    if stage == "company":
      return _error("Företag hittades inte", 404)
    if stage == "settings":
      return _error(SETTINGS_MISSING_MESSAGE, 400)
    if stage == "account":
      return _error("Kunde inte läsa bankkontot som betalfilen betalar från. Försök igen.", 500)
    return _error("Inga anställda i lönekörningen", 400)
  return _error("Betalfilen kunde inte skapas", 400)


def _pain001_response(result: dict[str, Any]) -> Response:
  if not result["ok"]:
    return _pain001_error(result)
  return file_response(node_buffer(result["content"], "utf-8"), filename=result["filename"], content_type="application/xml; charset=utf-8")


@router.get("/salary/runs/{run_id}/payment/pain001", summary="Download the salary run's pain.001 payment file", response_model=None)
@with_route_context("salary.run.payment.pain001", require_write=True)
async def get_salary_pain001(ctx: RouteContext, run_id: str) -> Response:
  return _pain001_response(await build_salary_payment_file(ctx.session, company_id=ctx.company_id, run_id=run_id, user_id=ctx.user.id, file_format="pain001"))


@router.post("/salary/runs/{run_id}/payment/pain001", summary="Make a new version of the salary run's pain.001 payment file", response_model=None)
@with_route_context("salary.run.payment.pain001.new_version", require_write=True)
async def create_salary_pain001_version(request: Request, ctx: RouteContext, run_id: str) -> Response:
  """New message and transaction ids, so the bank takes the file although an earlier one for the run reached it
  (crm#1219). The body carries the person's confirmation that the earlier file was not approved at the bank. Every
  later GET returns this version."""
  try:
    body = await validate_body(request, NewSalaryPaymentFileVersionSchema, log=ctx.log, operation="salary.run.payment.pain001.new_version")
  except ValidationFailed as failed:
    return failed.response
  return _pain001_response(
    await build_salary_payment_file(
      ctx.session,
      company_id=ctx.company_id,
      run_id=run_id,
      user_id=ctx.user.id,
      file_format="pain001",
      new_version=True,
      confirm_previous_not_approved=body.confirm_previous_not_approved,
    )
  )


@router.get("/salary/runs/{run_id}/payment/bg-lb", summary="Download the salary run's Bankgirot LB payment file", response_model=None)
@with_route_context("salary.run.payment.bg_lb", require_write=True)
async def get_salary_bg_lb(ctx: RouteContext, run_id: str) -> Response:
  result = await build_salary_payment_file(ctx.session, company_id=ctx.company_id, run_id=run_id, user_id=ctx.user.id, file_format="bg_lb")
  if not result["ok"]:
    return _bg_lb_error(result)
  # ISO 8859-1: the JS string re-encoded to Latin-1 bytes.
  return file_response(node_buffer(result["content"], "iso-8859-1"), filename=result["filename"], content_type="text/plain; charset=iso-8859-1")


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
  return file_response(pdf, filename=salary_bank_list_file_name(result["list"]), content_type="application/pdf", disposition="inline")


class PaymentAccountQuery(ZodModel):
  run_id: Uuid = OMIT


@router.get("/salary/payment-account", summary="The bank account the payment files pay from", response_model=None)
@with_route_context("salary.payment_account")
async def get_payment_account(request: Request, ctx: RouteContext) -> Response:
  """The account as the dashboard shows it (crm#1483): its summary (name, ledger account, last four of the IBAN), whether a
  pain.001 can be made from it, the bank whose upload instructions open first, and whether Swedbank's or Nordea's ids are
  needed. With run_id, a booked run answers the account its salary verifikat credits; without, the primary bank account.
  Reads only."""
  try:
    query = validate_query(request.query_params, PaymentAccountQuery)
  except ValidationFailed as failed:
    return failed.response
  result = await load_payment_file_account_view(ctx.session, ctx.company_id, ctx.log, query.run_id)
  if not result["ok"]:
    return error_response_from_code(result["code"], ctx.log, request_id=ctx.request_id)
  return js_json({"data": result["view"]})


def _is_calendar_date(value: str) -> bool:
  """z.iso.date(): YYYY-MM-DD and a date that exists."""
  try:
    return is_iso_date_shaped(value) and bool(date.fromisoformat(value))
  except ValueError:
    return False


class PaySalaryViaBankSchema(ZodModel):
  cash_account_id: Uuid
  # Omitted, the banking day before payday.
  execution_date: Annotated[ZString, refine(_is_calendar_date, "Invalid ISO date")] | None = None
  # The person confirms the net pay has not left another way (a paid or booked run, or one with a payment file).
  confirmed_unpaid: ZBool = OMIT
  # Every rule runs and the payments that would be created are answered; nothing is written. The dialog's preview.
  dry_run: ZBool = OMIT


@router.post("/salary/runs/{run_id}/payment/pay-via-bank", summary="Prepare the run's net pay as draft bank payments", status_code=201, response_model=None)
@with_route_context("salary.run.payment.pay_via_bank", require_write=True)
async def pay_salary_via_bank(request: Request, ctx: RouteContext, run_id: str) -> Response:
  """One draft per employee with a payout, to the account on the employee card. Nothing reaches the bank: the drafts are
  approved and signed with BankID like supplier payments. The rules live in api.salary.payment.pay_via_bank."""
  try:
    body = await validate_body(request, PaySalaryViaBankSchema)
  except ValidationFailed as failed:
    return failed.response
  outcome = await pay_via_bank.prepare_salary_bank_payment(
    OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log),
    salary_run_id=run_id,
    cash_account_id=body.cash_account_id,
    execution_date=body.execution_date,
    today=today_iso_stockholm(),
    confirmed_unpaid=body.confirmed_unpaid is True,
    dry_run=body.dry_run is True,
  )
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return js_json({"data": outcome.preview}) if outcome.dry_run else js_json({"data": outcome.data}, 201)
