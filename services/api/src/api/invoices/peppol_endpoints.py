"""Invoice Peppol routes (ports of src/app/api/invoices/[id]/peppol/**, invoicing.api.01), mounted at their paths
minus /api, registered on the invoices router (api.py imports this module):

  GET  /invoices/{id}/peppol              the invoice as Peppol BIS Billing 3 UBL (download)
  POST /invoices/{id}/peppol              stage that exact document as a delivery (nothing is sent)
  GET  /invoices/{id}/peppol/deliveries   the invoice's Peppol deliveries with the transport and access state
  POST /invoices/{id}/peppol/send         send the invoice over Peppol (ported by invoicing.api.10)

ensureInitialized() registered the configured Access Point adapter in Accounted (transports/index.ts); until that
registration is ported every `transport` here reports the truth of an empty registry: unavailable.

The services are shared with the v1 operations (api.invoices.peppol_send_service).
"""

from typing import Annotated, Any

from fastapi import Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.common.errors import error_response, error_response_from_code
from api.common.file_response import file_response
from api.common.http import private_no_store
from api.common.js_error import UNDEFINED
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.invoices.endpoints import _is_zod_uuid, router
from api.invoices.peppol_delivery import is_fiscal_period_missing_error, stage_peppol_delivery_as_actor
from api.invoices.peppol_document import PeppolRefusal, load_peppol_document
from api.invoices.peppol_send_service import list_invoice_peppol_deliveries, peppol_send_failure_message_en, send_invoice_via_peppol
from api.invoices.peppol_transport import get_peppol_transport_availability
from api.invoices.service import PeppolOperationContext

__all__ = ["router"]


# zod 4's text for a value outside z.enum(['0', '1']).
_INVALID_PREVIEW = 'Invalid option: expected one of "0"|"1"'


def _invalid_params(ctx: RouteContext) -> Response:
  """`z.object({ id: z.uuid() })` failing: VALIDATION_ERROR with the flattened field errors."""
  return private_no_store(error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"fields": {"id": ["Invalid UUID"]}}))


@router.get("/invoices/{invoice_id}/peppol", summary="Download an invoice as Peppol BIS Billing 3 XML", response_model=None)
@with_route_context("invoice.peppol")
async def download_peppol_xml(
  ctx: RouteContext,
  invoice_id: str,
  preview: Annotated[str | None, Query(description="1 downloads a draft without an invoice number as a marked preview; 0 or left out does not")] = None,
) -> Response:
  """The invoice's UBL 2.1 document, after the EN 16931 + Peppol + Sweden CIUS preflight; a failed preflight answers
  VALIDATION_ERROR with every issue and no partial XML. preview=1 downloads a draft that has no invoice number yet
  (accounted#44): placeholder number and OCR, a marked preview file that staging refuses. An invoice that has its number
  gets its real document either way."""
  fields: dict[str, list[str]] = {}
  if not _is_zod_uuid(invoice_id):
    fields["id"] = ["Invalid UUID"]
  if preview not in (None, "0", "1"):
    fields["preview"] = [_INVALID_PREVIEW]
  if fields:
    return private_no_store(error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"fields": fields}))
  loaded = await load_peppol_document(ctx.session, ctx.company_id, invoice_id, ctx.log, ctx.request_id, preview=preview == "1")
  if isinstance(loaded, PeppolRefusal):
    return loaded.response
  return file_response(
    loaded.document["xml"],
    filename=loaded.document["filename"],
    content_type="application/xml; charset=utf-8",
    cache_control="private, no-store",
    headers={"X-Content-Type-Options": "nosniff"},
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


def _summary_payload(delivery: dict[str, Any]) -> dict[str, Any]:
  return {
    key: delivery.get(key)
    for key in (
      "id",
      "idempotency_key",
      "recipient_scheme",
      "recipient_identifier",
      "xml_sha256",
      "provider",
      "provider_submission_id",
      "status",
      "status_at",
      "status_detail",
      "submitted_at",
      "terminal_at",
    )
  }


@router.post("/invoices/{invoice_id}/peppol/send", summary="Send an invoice over Peppol", response_model=None)
@with_route_context("invoice.peppol.send", require_write=True)
async def send_peppol(ctx: RouteContext, invoice_id: str) -> Response:
  """The gates, the lifecycle events and the issuance of a draft live in api.invoices.peppol_send_service, shared
  with the v1 operation invoices.send-peppol and gnubok_send_invoice_peppol. The response shapes are the ones the
  invoice page has always read. Accounted's maxDuration of 90 s (the connector waits up to 25 s for the lookup and
  50 s for the submit) has no Fortknox counterpart: the API has no platform timeout to outlast."""
  if not _is_zod_uuid(invoice_id):
    return _invalid_params(ctx)
  outcome = await send_invoice_via_peppol(PeppolOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log), invoice_id)
  if not outcome.ok:
    if outcome.error is not None:
      return private_no_store(error_response(outcome.error, ctx.log, request_id=ctx.request_id))
    message_en = peppol_send_failure_message_en(outcome)
    return private_no_store(
      error_response_from_code(
        outcome.code or "",
        ctx.log,
        request_id=ctx.request_id,
        details=outcome.details if outcome.details is not None else UNDEFINED,
        message_sv=outcome.message_sv,
        message_en=message_en,
      )
    )
  if outcome.dry_run:
    return private_no_store(JSONResponse(jsonable_encoder({"data": outcome.preview})))

  result = outcome.data
  if result["already_submitted"]:
    body = {
      "data": {
        "delivery": _summary_payload(result["delivery"]),
        "network_submitted": True,
        "already_submitted": True,
        "invoice_status": result["invoice_status"],
      }
    }
    return private_no_store(JSONResponse(jsonable_encoder(body)))
  body = {
    "data": {
      "delivery": _summary_payload(result["delivery"]),
      "network_submitted": True,
      "already_submitted": False,
      "recipient": result["recipient"],
      "invoice_status": result["invoice_status"],
      "journal_entry_id": result["journal_entry_id"],
      "issuance": result["issuance"],
    }
  }
  return private_no_store(JSONResponse(jsonable_encoder(body), status_code=201))
