"""An invoice to the customer's digital mailbox (ports of src/app/api/invoices/[id]/digital-mailbox/..., invoicing.api.15),
registered on the invoices router:

  GET  /invoices/{invoice_id}/digital-mailbox        What each provider can do with the invoice, and its earlier sends
  POST /invoices/{invoice_id}/digital-mailbox/send   Send it through Kivra or Billo
"""

from typing import Any, Literal

from fastapi import Request
from starlette.responses import Response

from api.bookkeeping.service import is_bookkeeping_error
from api.common.errors import error_response, error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import ZodModel, ZodValidationError, parse
from api.invoices import digital_mailbox_send
from api.invoices.endpoints import _json, router


class SendDigitalMailboxSchema(ZodModel):
  provider: Literal["kivra", "billo"]


@router.get("/invoices/{invoice_id}/digital-mailbox", summary="Get an invoice's digital mailbox options", response_model=None)
@with_route_context("invoice.digital_mailbox.get")
async def get_invoice_digital_mailbox(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Whether the invoice can go to Kivra or Billo, why not, and the sends it already has."""
  options = await digital_mailbox_send.invoice_mailbox_options(ctx.session, ctx.company_id, invoice_id)
  if options is None:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  dispatches = await digital_mailbox_send.list_invoice_mailbox_dispatches(ctx.session, ctx.company_id, invoice_id)
  return _json({"data": {"options": options, "dispatches": dispatches}}, headers=PRIVATE_NO_STORE_HEADERS)


@router.post("/invoices/{invoice_id}/digital-mailbox/send", summary="Send an invoice to a digital mailbox", response_model=None)
@with_route_context("invoice.digital_mailbox.send", require_write=True)
async def send_invoice_digital_mailbox(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Send the invoice through the chosen provider. A draft is numbered, issued and booked on the way."""
  try:
    body: SendDigitalMailboxSchema = parse(SendDigitalMailboxSchema, json_parse(await request.body()))
  except (ZodValidationError, ValueError, RecursionError):
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"field": "provider"})

  outcome = await digital_mailbox_send.send_invoice_to_digital_mailbox(ctx.session, ctx.company_id, ctx.user.id, invoice_id, body.provider, log=ctx.log)
  if outcome["ok"]:
    return _json({"data": outcome["data"]}, headers=PRIVATE_NO_STORE_HEADERS)
  # The engine's own refusal (a locked period, an account outside the chart) says what to fix, as on the send and mark-sent routes.
  booking_error = outcome.get("bookingError")
  if is_bookkeeping_error(booking_error):
    return error_response(booking_error, ctx.log, request_id=ctx.request_id)
  extra: dict[str, Any] = {}
  if outcome.get("details"):
    extra["details"] = outcome["details"]
  if outcome.get("messageSv"):
    extra |= {"message_sv": outcome["messageSv"], "message_en": outcome.get("messageEn")}
  if outcome.get("remediation"):
    extra["remediation"] = outcome["remediation"]
  return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id, **extra)
