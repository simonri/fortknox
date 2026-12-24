"""The Dröjsmålsränta page's routes (ports of src/app/api/invoices/late-payment-interest/..., invoicing.api.15), registered
on the invoices router:

  GET  /invoices/late-payment-interest            Dröjsmålsränta per customer invoice
  POST /invoices/late-payment-interest/invoices   Skapa räntefaktura: one draft per customer and currency
"""

from typing import Annotated

from fastapi import Request
from starlette.responses import Response

from api.common.api_schemas._shared import IsoDate, Uuid
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel, max_len, min_len
from api.invoices.endpoints import _json, router
from api.invoices.late_interest_invoices import LateInterestRefusal, create_late_interest_invoices
from api.invoices.late_payment_interest_report import get_late_payment_interest_report


class LatePaymentInterestQuerySchema(ZodModel):
  """latePaymentInterestInputSchema (lib/operations/late-payment-interest.ts; agent.api.21 ports the operation)."""

  # Compute up to this date: payments after it are ignored and open invoices accrue to it. Default today, Europe/Stockholm.
  as_of: IsoDate = OMIT


class CreateLateInterestInvoicesSchema(ZodModel):
  # The late-paid invoices the page offered, as it showed them.
  invoice_ids: Annotated[list[Uuid], min_len(1), max_len(500)]


@router.get("/invoices/late-payment-interest", summary="Read the late payment interest report", response_model=None)
@with_route_context("invoices.late_payment_interest")
async def get_late_payment_interest(request: Request, ctx: RouteContext) -> Response:
  """The interest each customer invoice paid late has earned, and what each overdue unpaid invoice has accrued."""
  try:
    query = validate_query(request.query_params, LatePaymentInterestQuerySchema, log=ctx.log, operation="invoices.late_payment_interest")
  except ValidationFailed as e:
    return e.response
  as_of = query.as_of if query.as_of is not None else today_iso_stockholm()
  return _json({"data": await get_late_payment_interest_report(ctx.session, ctx.company_id, as_of)})


@router.post("/invoices/late-payment-interest/invoices", summary="Create late payment interest invoice drafts", response_model=None)
@with_route_context("invoices.late_payment_interest.create_invoices", require_write=True)
async def create_late_interest_invoice_drafts(request: Request, ctx: RouteContext) -> Response:
  """One unnumbered draft per customer and currency, charging the dröjsmålsränta of the named invoices. Nothing is sent or
  booked: the drafts are reviewed and sent like any invoice. 409 when a named invoice may no longer be charged (charged since,
  or not paid in full)."""
  try:
    body = await validate_body(request, CreateLateInterestInvoicesSchema, log=ctx.log, operation="invoices.late_payment_interest.create_invoices")
  except ValidationFailed as e:
    return e.response
  try:
    result = await create_late_interest_invoices(ctx.session, ctx.company_id, ctx.user.id, body.invoice_ids, ctx.log)
  except PortStub:
    raise
  except Exception as e:
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if isinstance(result, LateInterestRefusal):
    return error_response_from_code(result.code, ctx.log, request_id=ctx.request_id, details=result.details or UNDEFINED)
  if not result.created:
    first = result.failed[0]
    return error_response_from_code(first["code"], ctx.log, request_id=ctx.request_id, details={**first.get("details", {}), "failed": result.failed})
  return _json({"data": {"created": result.created, "failed": result.failed}}, 201)
