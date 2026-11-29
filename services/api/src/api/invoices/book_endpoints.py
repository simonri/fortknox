"""Invoice booking routes (ports of src/app/api/invoices/[id]/book and bulk-book, invoicing.api.01), mounted at their
paths minus /api, registered on the invoices router (api.py imports this module):

  POST /invoices/{id}/book     the explicit Bokför step of a deferred-booking company (#967)
  POST /invoices/bulk-book     one Bokför for many invoices, per-item outcomes

The rules live in api.invoices.book_service, shared with the v1 operations and the MCP tools.
"""

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.common.api_schemas.invoices import InvoicesBulkBookSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.invoices.book_service import book_invoice, bulk_book_invoices
from api.invoices.endpoints import router

__all__ = ["router"]


@router.post("/invoices/{invoice_id}/book", summary="Book a sent invoice's revenue verifikat", response_model=None)
@with_route_context("invoice.book", require_write=True)
async def book_invoice_route(ctx: RouteContext, invoice_id: str) -> Response:
  """{data: <the booked invoice row>, journal_entry_id, warnings?} (warnings: [{code, message}] in Swedish)."""
  outcome = await book_invoice(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log, invoice_id=invoice_id)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse(jsonable_encoder({"data": outcome.preview}))
  body: dict[str, Any] = {"data": outcome.data["invoice"], "journal_entry_id": outcome.data["journal_entry_id"]}
  warnings = [{"code": w["code"], "message": w["message_sv"]} for w in outcome.warnings]
  if warnings:
    body["warnings"] = warnings
  return JSONResponse(jsonable_encoder(body))


@router.post("/invoices/bulk-book", summary="Book many customer invoices", response_model=None)
@with_route_context("invoice.bulk_book", require_write=True)
async def bulk_book_invoices_route(request: Request, ctx: RouteContext) -> Response:
  """{data: {results: [{id, status: booked|failed, journal_entry_id?, error_code?, error?}], summary}}."""
  try:
    parsed = zod_output(await validate_body(request, InvoicesBulkBookSchema))
  except ValidationFailed as failed:
    return failed.response
  outcome = await bulk_book_invoices(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log, ids=[str(i) for i in parsed["ids"]])
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse(jsonable_encoder({"data": outcome.preview}))
  return JSONResponse(jsonable_encoder({"data": outcome.data}))
