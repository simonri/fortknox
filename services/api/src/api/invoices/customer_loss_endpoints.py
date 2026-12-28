"""Kundförlust on a customer invoice (port of src/app/api/invoices/[id]/customer-loss/route.ts, invoicing.api.15), registered
on the invoices router:

  GET  /invoices/{invoice_id}/customer-loss   The invoice's decisions and what can be decided now
  POST /invoices/{invoice_id}/customer-loss   Record a befarad or konstaterad kundförlust, or a recovery
"""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Request
from pydantic import Field
from starlette.responses import Response

from api.common.api_schemas._shared import AccountNumber, IsoDate, Uuid
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.switches.customer_loss_switch import customer_loss_enabled
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZMoney, ZodModel, ZString, gt, lte, max_len, min_len, trim
from api.invoices import customer_loss, customer_loss_doubtful
from api.invoices.endpoints import _is_zod_uuid, _json, router

type _Reason = Annotated[ZString, trim(), min_len(1), max_len(500)]


class _Doubtful(ZodModel):
  kind: Literal["doubtful"]
  entry_date: IsoDate = OMIT
  reason: _Reason


class _Confirmed(ZodModel):
  kind: Literal["confirmed"]
  entry_date: IsoDate = OMIT
  reason: _Reason
  evidence_document_id: Uuid | None = None


class _Recovered(ZodModel):
  kind: Literal["recovered"]
  entry_date: IsoDate = OMIT
  reason: _Reason
  amount: Annotated[ZMoney, gt(0), lte(1_000_000_000)]
  payment_account: AccountNumber = OMIT


RecordCustomerLossSchema = Annotated[_Doubtful | _Confirmed | _Recovered, Field(discriminator="kind")]


@router.get("/invoices/{invoice_id}/customer-loss", summary="Get an invoice's customer loss decisions", response_model=None)
@with_route_context("invoice.customer-loss.get")
async def get_customer_loss(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """What has been decided about the claim, and which decisions the invoice takes now."""
  if not _is_zod_uuid(invoice_id):
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id)
  state = await customer_loss.load_customer_loss_state(ctx.session, ctx.company_id, UUID(invoice_id))
  if state is None:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  view = customer_loss.build_customer_loss_view(state, enabled=customer_loss_enabled(), today=today_iso_stockholm())
  return _json({"data": view}, headers={"Cache-Control": "no-store"})


@router.post("/invoices/{invoice_id}/customer-loss", summary="Record a customer loss decision", response_model=None)
@with_route_context("invoice.customer-loss.record", require_write=True)
async def record_customer_loss(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """doubtful sets the claim aside, confirmed writes it off with its output VAT, recovered books money that came in on a
  written-off claim."""
  if not customer_loss_enabled():
    return error_response_from_code("CUSTOMER_LOSS_DISABLED", ctx.log, request_id=ctx.request_id)
  if not _is_zod_uuid(invoice_id):
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id)
  try:
    body: Any = await validate_body(request, RecordCustomerLossSchema, log=ctx.log, operation="invoice.customer-loss.record")
  except ValidationFailed as e:
    return e.response

  params: dict[str, Any] = {
    "invoiceId": invoice_id,
    "entryDate": body.entry_date or today_iso_stockholm(),
    "reason": body.reason,
    "decidedBy": ctx.user.id,
  }
  if isinstance(body, _Confirmed):
    params["evidenceDocumentId"] = str(body.evidence_document_id) if body.evidence_document_id else None
    outcome = await customer_loss.record_confirmed_loss(ctx.session, ctx.company_id, ctx.user.id, params)
  elif isinstance(body, _Recovered):
    params |= {"amount": body.amount, "paymentAccount": body.payment_account}
    outcome = await customer_loss.record_recovered_loss(ctx.session, ctx.company_id, ctx.user.id, params)
  else:
    outcome = await customer_loss_doubtful.record_doubtful_loss(ctx.session, ctx.company_id, ctx.user.id, params)

  if not outcome["ok"]:
    return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id, details=outcome.get("details", UNDEFINED))
  return _json(
    {
      "data": {
        "write_off_id": outcome["writeOffId"],
        "journal_entry_id": outcome["journalEntryId"],
        "invoice_status": outcome["invoiceStatus"],
        "amount": outcome["amount"],
      }
    }
  )
