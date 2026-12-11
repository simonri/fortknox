"""Supplier-invoice reads on static paths: ports of src/app/api/supplier-invoices/exists/route.ts and
lifecycle/route.ts (purchasing.api.01). Registered before /supplier-invoices/{id}.

  GET /supplier-invoices/exists?supplier_id=&number=   the editor's pre-submit duplicate warning
  GET /supplier-invoices/lifecycle[?ids=a,b,c]         the derived lifecycle stage per invoice, with counts
"""

from typing import Any

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import JSONResponse, Response

from api.bookkeeping.rows import pg_row
from api.common.api_schemas.purchasing import SupplierInvoiceExistsQuerySchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import zod_output
from api.supplier_invoices.lifecycle_stages import compute_supplier_invoice_lifecycle, count_by_stage
from api.supplier_invoices.router import router


@router.get("/supplier-invoices/exists", summary="Check whether a supplier invoice number exists", response_model=None)
@with_route_context("supplier_invoice.exists")
async def supplier_invoice_exists(request: Request, ctx: RouteContext) -> Response:
  """Index-only duplicate lookup mirroring the partial unique index idx_supplier_invoices_company_supplier_number:
  (company_id, supplier_id, supplier_invoice_number) WHERE the number is set and status NOT IN ('credited',
  'reversed'). The create route's structured 409 stays the authoritative backstop."""
  try:
    query: dict[str, Any] = zod_output(validate_query(request.query_params, SupplierInvoiceExistsQuerySchema, log=ctx.log, operation="supplier_invoice.exists"))
  except ValidationFailed as failed:
    return failed.response
  try:
    async with ctx.session.begin_nested():
      row = (
        (
          await ctx.session.execute(
            text("""
              SELECT id, supplier_invoice_number, status FROM supplier_invoices
               WHERE company_id = :c AND supplier_id = CAST(:s AS uuid) AND supplier_invoice_number = :n AND status NOT IN ('credited', 'reversed')
               LIMIT 1
            """),
            {"c": ctx.company_id, "s": str(query["supplier_id"]), "n": query.get("number")},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as error:
    ctx.log.error("supplier_invoice exists lookup failed", error=str(error.orig))  # noqa: TRY400 -- the TS logged the error object, no stack
    return error_response(error, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": {"exists": True, "existing": pg_row(row)} if row is not None else {"exists": False}})


@router.get("/supplier-invoices/lifecycle", summary="Supplier invoice lifecycle stages", response_model=None)
@with_route_context("supplier_invoice.lifecycle")
async def supplier_invoice_lifecycle(request: Request, ctx: RouteContext) -> Response:
  """The derived lifecycle stage per invoice (Inkommen → Avstämd) plus counts per stage: the Inköp pipeline bar and
  the invoice page's flow strip."""
  raw = request.query_params.get("ids")
  ids: list[str] | None = None
  if raw:
    ids = [s.strip() for s in raw.split(",") if s.strip()]
    if len(ids) == 0 or len(ids) > 150 or any(not is_uuid(i) for i in ids):
      return JSONResponse({"error": "Ogiltiga id"}, status_code=400)
  try:
    async with ctx.session.begin_nested():
      stages = await compute_supplier_invoice_lifecycle(ctx.session, ctx.company_id, ids)
  except Exception as error:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  return JSONResponse({"data": {"stages": stages, "counts": count_by_stage(stages.values())}})
