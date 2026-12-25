"""Supplier-invoice reads on static paths: ports of src/app/api/supplier-invoices/exists/route.ts and
lifecycle/route.ts (purchasing.api.01). Registered before /supplier-invoices/{id}.

  GET /supplier-invoices/exists?supplier_id=&number=&reference=[&invoice_date=&total=&currency=]
                                                       the editor's pre-submit duplicate warnings
  GET /supplier-invoices/lifecycle[?ids=a,b,c]         the derived lifecycle stage per invoice, with counts
"""

from typing import Any

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.common.api_schemas.purchasing import SupplierInvoiceExistsQuerySchema
from api.common.error_messages import get_error_message
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import zod_output
from api.supplier_invoices.duplicate_lookup import lookup_supplier_invoice_duplicates
from api.supplier_invoices.lifecycle_stages import compute_supplier_invoice_lifecycle, count_by_stage
from api.supplier_invoices.router import router


@router.get("/supplier-invoices/exists", summary="Check whether a supplier invoice number exists", response_model=None)
@with_route_context("supplier_invoice.exists")
async def supplier_invoice_exists(request: Request, ctx: RouteContext) -> Response:
  """The supplier-invoice editor's advisory warnings, among the supplier's live invoices (not credited, not reversed):

  - number: the invoice that holds it, with the verifikat it is booked on. The create route's structured 409 stays the
    authoritative backstop.
  - reference: the payment reference on other invoices of the supplier, under another number. Never refused anywhere: the
    editor asks for an acknowledgement while it sits on one invoice only, or when one of them is the same document again
    (`twin`: the same invoice_date and amount to pay, in the same currency).

  Every invoice named says where its payment stands (`payment`). The rules live in duplicate_lookup.py."""
  try:
    query: dict[str, Any] = zod_output(validate_query(request.query_params, SupplierInvoiceExistsQuerySchema, log=ctx.log, operation="supplier_invoice.exists"))
  except ValidationFailed as failed:
    return failed.response
  found = await lookup_supplier_invoice_duplicates(
    ctx.session,
    ctx.company_id,
    supplier_id=query["supplier_id"],
    number=query.get("number"),
    reference=query.get("reference"),
    invoice_date=str(query["invoice_date"]) if query.get("invoice_date") else None,
    total=query.get("total"),
    currency=query.get("currency"),
  )
  # `exists` and `existing` answer the number, as they always did.
  data: dict[str, Any] = {"exists": found["number"] is not None}
  if found["number"] is not None:
    data["existing"] = found["number"]
  if found["reference"] is not None:
    data["reference"] = found["reference"]
  return JSONResponse({"data": data})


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
