"""Invoice Peppol routes (ports of src/app/api/invoices/[id]/peppol/**, invoicing.api.01), mounted at their paths
minus /api, registered on the invoices router (api.py imports this module):

  GET  /invoices/{id}/peppol/deliveries   the invoice's Peppol deliveries with the transport and access state

The services are shared with the v1 operations (api.invoices.peppol_send_service).
"""

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.common.errors import error_response_from_code
from api.common.http import private_no_store
from api.common.route_context import RouteContext, with_route_context
from api.invoices.endpoints import _is_zod_uuid, router
from api.invoices.peppol_send_service import list_invoice_peppol_deliveries

__all__ = ["router"]


def _invalid_params(ctx: RouteContext) -> Response:
  """`z.object({ id: z.uuid() })` failing: VALIDATION_ERROR with the flattened field errors."""
  return private_no_store(error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"fields": {"id": ["Invalid UUID"]}}))


@router.get("/invoices/{invoice_id}/peppol/deliveries", summary="Peppol deliveries of an invoice", response_model=None)
@with_route_context("invoice.peppol.deliveries.list")
async def list_peppol_deliveries(ctx: RouteContext, invoice_id: str) -> Response:
  """{data: deliveries, transport, access}: minimized delivery status (never the XML), whether an access point is
  switched on, and the company's Peppol access."""
  if not _is_zod_uuid(invoice_id):
    return _invalid_params(ctx)
  outcome = await list_invoice_peppol_deliveries(ctx.session, ctx.company_id, invoice_id)
  if not outcome.ok:
    return private_no_store(operations.session_failure_response(outcome, ctx.log, ctx.request_id))
  data = outcome.data
  return private_no_store(JSONResponse(jsonable_encoder({"data": data["deliveries"], "transport": data["transport"], "access": data["access"]})))
