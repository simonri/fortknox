"""Skatteverket routes (src/app/api/skatteverket/**)."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.route_context import RouteContext, with_route_context
from api.salary.payment_endpoints import js_json
from api.skatteverket import tax_payments
from api.skatteverket.repository import TaxPaymentRepository
from api.skatteverket.tax_payments import INVALID_PERIOD_SV, TaxPaymentFileRefused, TaxPaymentPeriodConflict, parse_tax_period

router = APIRouter(tags=["skatteverket"])


@router.get("/skatteverket/tax-payments/{period}", summary="Payment status of an AGI period's tax and contributions", response_model=None)
@with_route_context("tax_payment.status")
async def get_tax_payment_status(request: Request, ctx: RouteContext, period: str) -> Response:
  """The AGI declaration's totals and payment tracking, its payment due date, the refusal to pay it and the bank payment made towards it
  (api.skatteverket.tax_payments), so the panel renders without loading the full declaration; null without a declaration."""
  parsed = parse_tax_period(period)
  if parsed is None:
    return JSONResponse({"error": "Ogiltig period. Använd YYYY-MM."}, status_code=400)
  return js_json({"data": await tax_payments.tax_payment_status(ctx.session, ctx.company_id, ctx.log, period, *parsed)})


@router.get("/skatteverket/tax-payments/{period}/payment-file", summary="Download the payment file for an AGI period's tax", response_model=None)
@with_route_context("tax_payment.payment_file", require_write=True)
async def get_tax_payment_file(
  request: Request,
  ctx: RouteContext,
  period: str,
  file_format: Annotated[str, Query(alias="format", description="bg_lb (Bankgirot LB) or pain001 (ISO 20022).")] = "bg_lb",
) -> Response:
  """The file that pays the period's skatt + arbetsgivaravgifter to the skattekonto. require_write: this GET stamps
  tax_payment_file_generated_at on the declaration."""
  parsed = parse_tax_period(period)
  if parsed is None:
    return JSONResponse({"error": INVALID_PERIOD_SV}, status_code=400)
  if file_format not in ("bg_lb", "pain001"):
    return JSONResponse({"error": "Ogiltigt filformat. Använd bg_lb eller pain001."}, status_code=400)
  try:
    file = await tax_payments.build_tax_payment_file(ctx.session, ctx.company_id, period, *parsed, file_format)
  except TaxPaymentFileRefused as refused:
    return JSONResponse({"error": refused.message}, status_code=refused.status_code)
  except TaxPaymentPeriodConflict as refused:
    conflict = refused.conflict
    return error_response_from_code(
      conflict["code"],
      ctx.log,
      request_id=ctx.request_id,
      details=conflict["details"],
      message_sv=conflict["messageSv"],
      message_en=conflict["messageEn"],
    )
  return file_response(file.content, filename=file.filename, content_type=file.content_type)


@router.post("/skatteverket/tax-payments/{period}/mark-paid", summary="Mark an AGI period's tax payment as paid", response_model=None)
@with_route_context("tax_payment.mark_paid", require_write=True)
async def mark_tax_payment_paid(request: Request, ctx: RouteContext, period: str) -> Response:
  """The user's own confirmation that the period's payment (skatt + avgifter) is made. The skattekonto sync sets the same
  flag when the period's AGI debit row is booked with the exact declared amount and the account is not in deficit
  (api.skatteverket.agi_tax_settlement)."""
  parsed = parse_tax_period(period)
  if parsed is None:
    return JSONResponse({"error": INVALID_PERIOD_SV}, status_code=400)
  repository = TaxPaymentRepository(ctx.session, ctx.company_id)
  agi_id = await repository.agi_declaration_id(*parsed)
  if agi_id is None:
    return JSONResponse({"error": f"Ingen AGI för perioden {period}."}, status_code=404)
  try:
    async with ctx.session.begin_nested():
      await repository.mark_paid(agi_id, datetime.now(UTC))
  except SQLAlchemyError as error:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  return JSONResponse({"data": {"ok": True}})
