"""The document of a self-billing invoice: port of src/app/api/supplier-invoices/[id]/self-billing-pdf/route.ts
(purchasing.api.07)."""

from fastapi import Request
from starlette.responses import Response

from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.http import private_no_store
from api.common.route_context import RouteContext, with_route_context
from api.supplier_invoices.router import router
from api.supplier_invoices.self_billing import document


@router.get("/supplier-invoices/{invoice_id}/self-billing-pdf", summary="The document of a self-billing invoice", response_model=None)
@with_route_context("supplier_invoice.self_billing_pdf")
async def get_self_billing_pdf(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """The självfaktura the company issued in the supplier's name, rendered from the stored row. `?disposition=inline` opens
  it in the browser; anything else downloads it. 404 when the invoice is not this company's or is an ordinary supplier
  invoice (its document is the supplier's, in the archive)."""
  try:
    outcome = await document.render_stored_self_billing_pdf(ctx.session, ctx.company_id, invoice_id)
  except Exception as error:
    ctx.log.exception("self-billing PDF render failed", error=str(error), requestId=ctx.request_id, supplierInvoiceId=invoice_id)
    outcome = "SI_SELF_BILL_DOCUMENT_UNAVAILABLE"
  if isinstance(outcome, str):
    code = "SI_NOT_FOUND" if outcome == "SI_SELF_BILL_NOT_SELF_BILLED" else outcome
    return private_no_store(error_response_from_code(code, ctx.log, request_id=ctx.request_id))
  return file_response(
    outcome.buffer,
    filename=outcome.filename,
    content_type="application/pdf",
    disposition="inline" if request.query_params.get("disposition") == "inline" else "attachment",
    cache_control="private, no-store",
    headers={"Content-Length": str(len(outcome.buffer)), "X-Content-Type-Options": "nosniff"},
  )
