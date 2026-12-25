"""Skatteverket routes (src/app/api/skatteverket/**)."""

import re
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.common.error_messages import get_error_message
from api.common.route_context import RouteContext, with_route_context
from api.skatteverket.repository import TaxPaymentRepository

router = APIRouter(tags=["skatteverket"])


@router.post("/skatteverket/tax-payments/{period}/mark-paid", summary="Mark an AGI period's tax payment as paid", response_model=None)
@with_route_context("tax_payment.mark_paid", require_write=True)
async def mark_tax_payment_paid(request: Request, ctx: RouteContext, period: str) -> Response:
  """The user's own confirmation that the period's payment (skatt + avgifter) is made. The skattekonto sync sets the same
  flag when the period's AGI debit row is booked with the exact declared amount and the account is not in deficit
  (api.skatteverket.agi_tax_settlement)."""
  match = re.fullmatch(r"([0-9]{4})-([0-9]{2})", period)
  if not match:
    return JSONResponse({"error": "Ogiltig period. Använd YYYY-MM (t.ex. 2026-04)."}, status_code=400)
  repository = TaxPaymentRepository(ctx.session, ctx.company_id)
  agi_id = await repository.agi_declaration_id(int(match[1]), int(match[2]))
  if agi_id is None:
    return JSONResponse({"error": f"Ingen AGI för perioden {period}."}, status_code=404)
  try:
    async with ctx.session.begin_nested():
      await repository.mark_paid(agi_id, datetime.now(UTC))
  except SQLAlchemyError as error:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  return JSONResponse({"data": {"ok": True}})
