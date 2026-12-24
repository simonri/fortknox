"""VAT routes (src/app/api/vat/**): POST /vat/validate checks an EU VAT number against VIES."""

from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.common.api_schemas.periods import ValidateVatNumberSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.companies.permissions import caller_can_write_company
from api.invoices import service as invoices
from api.onboarding import service as onboarding
from api.vat import service as vat
from api.vat.repository import VatCustomerRepository

router = APIRouter(tags=["vat"])


@router.post("/vat/validate", summary="Check an EU VAT number against VIES", response_model=None)
@with_route_context("vat.validate")
async def validate_vat_number(request: Request, ctx: RouteContext) -> Response:
  """Answers the VatValidationResult. With `customer_id` and a valid number the customer's validated columns are written and
  its open drafts re-derive their VAT header (reverse charge once the number is validated); issued invoices never move."""
  # VIES is a live external call to the EU Commission: block in the sandbox so the demo can't generate background traffic
  # against it.
  blocked = await onboarding.guard_sandbox(ctx.session, ctx.company_id)
  if blocked:
    return blocked
  try:
    body = zod_output(await validate_body(request, ValidateVatNumberSchema))
  except ValidationFailed as failed:
    return failed.response

  validation = await vat.validate_vat_number(body["vat_number"])
  customer_id = body.get("customer_id")
  # The route has no write gate; the customers' UPDATE policy (current_user_can_write) let a viewer's write touch no row.
  if customer_id and validation["valid"] and await caller_can_write_company(ctx.session, ctx.company_id, ctx.user.id):
    try:
      async with ctx.session.begin_nested():
        await VatCustomerRepository(ctx.session).mark_vat_number_validated(ctx.company_id, customer_id, validation["vat_number"], datetime.now(UTC))
    except SQLAlchemyError as error:
      # The TS never read this update's error: the answer is VIES' verdict either way.
      ctx.log.warn("vat.validate: the customer's VAT status was not written", {"error": str(error)})
    await invoices.sync_draft_vat_headers_for_customer(ctx.session, ctx.company_id, customer_id)

  return JSONResponse({key: value for key, value in validation.items() if value is not None})
