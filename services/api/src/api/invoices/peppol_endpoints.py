"""Invoice Peppol routes (ports of src/app/api/invoices/[id]/peppol/**, invoicing.api.01), mounted at their paths
minus /api, registered on the invoices router (api.py imports this module):

  GET  /invoices/{id}/peppol              the invoice as Peppol BIS Billing 3 UBL (download)
  POST /invoices/{id}/peppol              stage that exact document as a delivery (nothing is sent)
  GET  /invoices/{id}/peppol/deliveries   the invoice's Peppol deliveries with the transport and access state

ensureInitialized() registered the configured Access Point adapter in Accounted (transports/index.ts); until that
registration is ported every `transport` here reports the truth of an empty registry: unavailable.

The services are shared with the v1 operations (api.invoices.peppol_send_service).
"""

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.common.content_disposition import content_disposition
from api.common.errors import error_response, error_response_from_code
from api.common.http import private_no_store
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.invoices.endpoints import _is_zod_uuid, router
from api.invoices.peppol_delivery import is_fiscal_period_missing_error, stage_peppol_delivery_as_actor
from api.invoices.peppol_document import PeppolRefusal, load_peppol_document
from api.invoices.peppol_send_service import list_invoice_peppol_deliveries
from api.invoices.peppol_transport import get_peppol_transport_availability

__all__ = ["router"]


def _invalid_params(ctx: RouteContext) -> Response:
  """`z.object({ id: z.uuid() })` failing: VALIDATION_ERROR with the flattened field errors."""
  return private_no_store(error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"fields": {"id": ["Invalid UUID"]}}))


@router.get("/invoices/{invoice_id}/peppol", summary="Download an invoice as Peppol BIS Billing 3 XML", response_model=None)
@with_route_context("invoice.peppol")
async def download_peppol_xml(ctx: RouteContext, invoice_id: str) -> Response:
  """The invoice's UBL 2.1 document, after the EN 16931 + Peppol + Sweden CIUS preflight; a failed preflight answers
  VALIDATION_ERROR with every issue and no partial XML."""
  if not _is_zod_uuid(invoice_id):
    return _invalid_params(ctx)
  loaded = await load_peppol_document(ctx.session, ctx.company_id, invoice_id, ctx.log, ctx.request_id)
  if isinstance(loaded, PeppolRefusal):
    return loaded.response
  return Response(
    content=loaded.document["xml"].encode(),
    status_code=200,
    headers={
      "Content-Type": "application/xml; charset=utf-8",
      "Content-Disposition": content_disposition("attachment", loaded.document["filename"]),
      "Cache-Control": "private, no-store",
      "X-Content-Type-Options": "nosniff",
    },
  )


@router.post("/invoices/{invoice_id}/peppol", summary="Stage an invoice's Peppol BIS Billing 3 document", response_model=None)
@with_route_context("invoice.peppol.stage", require_write=True)
async def stage_peppol_document(ctx: RouteContext, invoice_id: str) -> Response:
  """Stage the exact XML as a delivery (201). Nothing goes to the network here: `network_submitted` is false and
  `transport` says whether an access point is switched on."""
  if not _is_zod_uuid(invoice_id):
    return _invalid_params(ctx)
  loaded = await load_peppol_document(ctx.session, ctx.company_id, invoice_id, ctx.log, ctx.request_id)
  if isinstance(loaded, PeppolRefusal):
    return loaded.response
  try:
    delivery = await stage_peppol_delivery_as_actor(ctx.session, ctx.company_id, invoice_id, ctx.user.id, loaded.document)
  except PortStub:
    raise
  except Exception as e:
    if is_fiscal_period_missing_error(e):
      return private_no_store(
        error_response_from_code(
          "PEPPOL_FISCAL_PERIOD_MISSING", ctx.log, request_id=ctx.request_id, details={"invoice_date": loaded.invoice.get("invoice_date")}
        )
      )
    return private_no_store(error_response(e, ctx.log, request_id=ctx.request_id))
  body = {
    "data": {
      "id": delivery["id"],
      "idempotency_key": delivery["idempotency_key"],
      "xml_sha256": delivery["xml_sha256"],
      "status": delivery["status"],
      "created_at": delivery["created_at"],
      "network_submitted": False,
      "transport": get_peppol_transport_availability(),
    }
  }
  return private_no_store(JSONResponse(jsonable_encoder(body), status_code=201))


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
