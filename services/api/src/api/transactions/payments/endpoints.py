"""Bank payments (ports of src/app/api/payments/**, banking.api.10):

  POST   /payments/allowance-requests       ask for more bank payments a month
  GET    /payments/availability             whether, from where and as whom the company can pay through the bank
  GET    /payments/creditor-lookup          the name Bankgirot has registered for a giro (without a giro: whether it is on)
  GET    /payments/giro-numbers             the giro numbers registered to the company
  GET    /payments/orders                   the company's payment orders
  POST   /payments/orders                   prepare orders from supplier invoices
  POST   /payments/orders/approve           approve drafts
  POST   /payments/orders/unapprove         back to draft
  POST   /payments/orders/skattekonto       prepare a payment in to the skattekonto
  POST   /payments/orders/{id}/cancel       cancel an order, at the bank when the bank has it
  POST   /payments/orders/{id}/resolve      a person says what the bank cannot
  GET    /payments/signing-links            the open signing links
  POST   /payments/signing-links            send the firmatecknare a link
  DELETE /payments/signing-links/{id}       cancel a link
  POST   /payments/signing                  send approved payments to the bank and start BankID
  POST   /payments/signing/{id}/poll        where the signing stands
  POST   /payments/signing/{id}/restart     start BankID again
  POST   /payments/signing/{id}/second-signature  the other signatory's BankID
  GET    /payments/usage                    the month's payments and accounts against the plan
  GET    /payments/verification             whether the provider has verified the company
  POST   /payments/verification             a link to the provider's verification form

The services are shared with the v1 operations and the MCP tools. The status cron is an actor (api.transactions.jobs).
"""

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.common.api_schemas._shared import Uuid
from api.common.dates import today_iso_stockholm
from api.common.invariants.uuid import is_uuid
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import js_trim, safe_parse
from api.companies import trusted_origin
from api.invoices.service import OperationOutcome
from api.transactions.endpoints import router
from api.transactions.operation_context import OperationContext
from api.transactions.payments import (
  allowance,
  bankgiro_lookup,
  order_availability,
  order_lifecycle,
  order_list,
  order_prepare,
  order_prepare_skattekonto,
  order_signing,
  order_signing_links,
  usage,
)
from api.transactions.payments.bankgiro_lookup_operations import CreditorLookupInputSchema, company_giro_numbers_to_output, creditor_lookup_to_output
from api.transactions.payments.order_request_signer import signer_from_request
from api.transactions.payments.order_skattekonto_sources import to_skattekonto_source
from api.transactions.payments.order_status import PAYMENT_ORDER_STATUSES
from api.transactions.payments.schemas import (
  AllowanceRequestSchema,
  ApprovePaymentOrdersSchema,
  CancelPaymentOrderSchema,
  CreditorLookupProbeSchema,
  IssueSigningLinkSchema,
  PaidSchema,
  PreparePaymentOrdersSchema,
  PrepareSkattekontoSchema,
  ResolvePaymentOrderSchema,
  SigningMethodSchema,
  SigningPollSchema,
  StartSigningSchema,
  StartVerificationSchema,
  UnapprovePaymentOrdersSchema,
)
from api.transactions.search_params import search_param


def _op(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _data(data: Any, status_code: int = 200) -> Response:
  return JSONResponse(jsonable_encoder({"data": data}), status_code=status_code)


def _answer(outcome: OperationOutcome, ctx: RouteContext, created_status: int = 200) -> Response:
  """The route answer of an operation: the failure envelope, a dry run's preview or the data."""
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return _data(outcome.preview) if outcome.dry_run else _data(outcome.data, created_status)


@router.post("/payments/allowance-requests", summary="Ask for more bank payments a month", response_model=None)
@with_route_context("payments.allowance_request", require_write=True)
async def request_allowance(request: Request, ctx: RouteContext) -> Response:
  """Begär fler betalningar: stores the request and mails support. One open request per company per day (409)."""
  try:
    body = await validate_body(request, AllowanceRequestSchema)
  except ValidationFailed as failed:
    return failed.response
  outcome = await allowance.request_more_bank_payments(
    ctx.session,
    allowance.AllowanceActor(company_id=ctx.company_id, user_id=ctx.user.id, email=ctx.user.email, log=ctx.log),
    monthly_payments_wanted=body.monthly_payments_wanted,
    message=js_trim(body.message or "") or None,
  )
  return _answer(outcome, ctx, 201)


@router.get("/payments/availability", summary="Get whether the company can pay through the bank", response_model=None)
@with_route_context("payments.availability")
async def get_availability(ctx: RouteContext) -> Response:
  return _data(await order_availability.get_payments_readiness(_op(ctx)))


@router.get("/payments/creditor-lookup", summary="Look up who a giro number belongs to", response_model=None)
@with_route_context("payments.creditor-lookup")
async def lookup_creditor(request: Request, ctx: RouteContext) -> Response:
  """Without a giro it is a probe: whether the premium lookup is on, asked before a dialog shows it. Advice, never a gate."""
  if not bankgiro_lookup.bankgiro_lookup_enabled():
    return _data({"enabled": False})
  op = _op(ctx)
  try:
    if not validate_query(request.query_params, CreditorLookupProbeSchema).giro:
      return _data({"enabled": await bankgiro_lookup.bankgiro_lookup_open(op)})
    params = validate_query(request.query_params, CreditorLookupInputSchema)
  except ValidationFailed as failed:
    return failed.response
  lookup = await bankgiro_lookup.lookup_creditor_name(op, {"giro": params.giro, "type": params.type, "ocr": params.ocr, "invoiceRef": params.invoice_ref})
  return _data(creditor_lookup_to_output(lookup))


@router.get("/payments/giro-numbers", summary="List the giro numbers registered to the company", response_model=None)
@with_route_context("payments.giro-numbers")
async def list_giro_numbers(ctx: RouteContext) -> Response:
  return _data(company_giro_numbers_to_output(await bankgiro_lookup.lookup_company_giro_numbers(_op(ctx))))


@router.get("/payments/orders", summary="List the payment orders", response_model=None)
@with_route_context("payment_orders.list")
async def list_orders(request: Request, ctx: RouteContext) -> Response:
  """The company's orders, newest first (200 at most), narrowed by ?status (comma-separated; an unknown status is
  dropped), ?supplier_invoice_id and ?salary_run_id."""
  wanted = [js_trim(part) for part in (search_param(request, "status") or "").split(",")]

  def uuid_of(name: str) -> str | None:
    value = search_param(request, name)
    return value if value and safe_parse(Uuid, value).success else None

  return _data(
    await order_list.list_payment_orders(
      ctx.session,
      ctx.company_id,
      statuses=[s for s in wanted if s in PAYMENT_ORDER_STATUSES],
      supplier_invoice_id=uuid_of("supplier_invoice_id"),
      salary_run_id=uuid_of("salary_run_id"),
    )
  )


@router.post("/payments/orders", summary="Prepare payment orders from supplier invoices", response_model=None)
@with_route_context("payment_orders.prepare", require_write=True)
async def prepare_orders(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, PreparePaymentOrdersSchema)
  except ValidationFailed as failed:
    return failed.response
  outcome = await order_prepare.prepare_payment_orders(
    _op(ctx),
    {
      "supplierInvoiceIds": body.supplier_invoice_ids,
      "cashAccountId": body.cash_account_id,
      "executionDate": body.execution_date,
      "useStatedPayeeFor": body.use_stated_payee_for,
      "today": today_iso_stockholm(),
      "dryRun": body.dry_run is True,
    },
  )
  return _answer(outcome, ctx, 201)


@router.post("/payments/orders/approve", summary="Approve payment orders", response_model=None)
@with_route_context("payment_orders.approve", require_write=True)
async def approve_orders(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, ApprovePaymentOrdersSchema)
  except ValidationFailed as failed:
    return failed.response
  input_ = {"orderIds": body.order_ids, "confirmedPayeeInvoiceIds": body.confirmed_payee_invoice_ids}
  return _answer(await order_lifecycle.approve_payment_orders(_op(ctx), input_), ctx)


@router.post("/payments/orders/unapprove", summary="Move approved payment orders back to draft", response_model=None)
@with_route_context("payment_orders.unapprove", require_write=True)
async def unapprove_orders(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, UnapprovePaymentOrdersSchema)
  except ValidationFailed as failed:
    return failed.response
  return _answer(await order_lifecycle.unapprove_payment_orders(_op(ctx), {"orderIds": body.order_ids}), ctx)


@router.post("/payments/orders/skattekonto", summary="Prepare a payment in to the skattekonto", response_model=None)
@with_route_context("payment_orders.prepare_skattekonto", require_write=True)
async def prepare_skattekonto(request: Request, ctx: RouteContext) -> Response:
  """Pays a declaration (vat_declaration, agi), every declaration due on a day (due_date) or the next charge."""
  try:
    body = await validate_body(request, PrepareSkattekontoSchema)
  except ValidationFailed as failed:
    return failed.response
  outcome = await order_prepare_skattekonto.prepare_skattekonto_payment_order(
    _op(ctx),
    {
      "cashAccountId": body.cash_account_id,
      "amount": body.amount,
      "executionDate": body.execution_date,
      "source": to_skattekonto_source(body),
      "today": today_iso_stockholm(),
      "dryRun": body.dry_run is True,
    },
  )
  return _answer(outcome, ctx, 201)


def _bank_signer(request: Request) -> dict[str, Any]:
  """The PSU context of a cancel or a lookup at the bank: the browser's IP address and user agent, no personnummer."""
  signer = signer_from_request(request, None)
  return {"ipAddress": signer["ipAddress"], "userAgent": signer["userAgent"]}


@router.post("/payments/orders/{order_id}/cancel", summary="Cancel a payment order", response_model=None)
@with_route_context("payment_orders.cancel", require_write=True)
async def cancel_order(request: Request, ctx: RouteContext, order_id: str) -> Response:
  """An order the bank has is cancelled there first. release_unsigned lets go of an unsigned payment the bank will not
  cancel."""
  try:
    body = await validate_body(request, CancelPaymentOrderSchema)
  except ValidationFailed as failed:
    return failed.response
  input_ = {"orderId": order_id, "signer": _bank_signer(request), "releaseUnsigned": body.release_unsigned is True}
  return _answer(await order_lifecycle.cancel_payment_order(_op(ctx), input_), ctx)


@router.post("/payments/orders/{order_id}/resolve", summary="Resolve a payment order whose outcome is unknown", response_model=None)
@with_route_context("payment_orders.resolve", require_write=True)
async def resolve_order(request: Request, ctx: RouteContext, order_id: str) -> Response:
  """A person says what the bank cannot: the payment is not at the bank, or it was paid and booked by a payment row."""
  try:
    body = await validate_body(request, ResolvePaymentOrderSchema)
  except ValidationFailed as failed:
    return failed.response
  input_ = {
    "orderId": order_id,
    "resolution": body.resolution,
    "supplierInvoicePaymentId": body.supplier_invoice_payment_id if isinstance(body, PaidSchema) else None,
    "signer": _bank_signer(request),
  }
  return _answer(await order_lifecycle.resolve_order(_op(ctx), input_), ctx)


@router.get("/payments/signing-links", summary="List the open payment signing links", response_model=None)
@with_route_context("payment_signing_link.list")
async def list_signing_links(ctx: RouteContext) -> Response:
  return _data(await order_signing_links.list_open_payment_signing_links(_op(ctx)))


@router.post("/payments/signing-links", summary="Create a payment signing link", response_model=None)
@with_route_context("payment_signing_link.issue", require_write=True)
async def issue_signing_link(request: Request, ctx: RouteContext) -> Response:
  """A signed link, valid 72 hours, that lets the firmatecknare sign the named orders without a login; mailed when
  recipient_email is given. The URL is answered once and never stored."""
  try:
    body = await validate_body(request, IssueSigningLinkSchema)
  except ValidationFailed as failed:
    return failed.response
  input_ = {"orderIds": body.order_ids, "recipientEmail": body.recipient_email, "note": body.note}
  return _answer(await order_signing_links.issue_payment_signing_link(_op(ctx), input_), ctx)


@router.delete("/payments/signing-links/{link_id}", summary="Cancel a payment signing link", response_model=None)
@with_route_context("payment_signing_link.cancel", require_write=True)
async def cancel_signing_link(ctx: RouteContext, link_id: str) -> Response:
  if not is_uuid(link_id):
    return _answer(OperationOutcome(ok=False, code="PAYMENT_SIGNING_LINK_NOT_FOUND"), ctx)
  return _answer(await order_signing_links.cancel_payment_signing_link(_op(ctx), {"signingLinkId": link_id}), ctx)


async def _signing_input(request: Request, ctx: RouteContext, body: SigningMethodSchema | StartSigningSchema) -> dict[str, Any]:
  """`returnOrigin`: where a signing on the bank's own page comes back, the trusted app origin this request came to."""
  return {
    "method": body.method,
    "signer": signer_from_request(request, body.personal_number, body.psu_authoriser_id),
    "returnOrigin": await trusted_origin.resolve_request_app_origin(request, on_lookup_failure="canonical", session=ctx.session),
  }


@router.post("/payments/signing", summary="Send approved payments to the bank and start BankID", response_model=None)
@with_route_context("payment_signing.start", require_write=True)
async def start_signing(request: Request, ctx: RouteContext) -> Response:
  """Answers the challenge (QR data or an autostart token) the person signs with; the browser then polls. For a bank that
  signs on its own page the challenge carries redirectUrl, and the browser comes back to /payments?signing=<batch>.
  Browser-only by design: signing money out is the account holder's own act. A run cut off mid-signing leaves its orders in
  payment with an unknown outcome, never failed."""
  try:
    body = await validate_body(request, StartSigningSchema)
  except ValidationFailed as failed:
    return failed.response
  input_ = {"orderIds": body.order_ids, **await _signing_input(request, ctx, body)}
  return _answer(await order_signing.start_payment_signing(_op(ctx), input_), ctx)


@router.post("/payments/signing/{batch_id}/poll", summary="Get where the BankID signing of payments stands", response_model=None)
@with_route_context("payment_signing.poll", require_write=True)
async def poll_signing(request: Request, ctx: RouteContext, batch_id: str) -> Response:
  """While pending it answers fresh QR data (the animated QR changes every second); once finalised it has read and applied
  each payment's status."""
  try:
    body = await validate_body(request, SigningPollSchema)
  except ValidationFailed as failed:
    return failed.response
  input_ = {"batchId": batch_id, "signer": signer_from_request(request, body.personal_number, body.psu_authoriser_id)}
  return _answer(await order_signing.poll_payment_signing(_op(ctx), input_), ctx)


@router.post("/payments/signing/{batch_id}/restart", summary="Start BankID again on a payment signing", response_model=None)
@with_route_context("payment_signing.restart", require_write=True)
async def restart_signing(request: Request, ctx: RouteContext, batch_id: str) -> Response:
  """For a signing whose payments wait unsigned at the bank."""
  try:
    body = await validate_body(request, SigningMethodSchema)
  except ValidationFailed as failed:
    return failed.response
  input_ = {"batchId": batch_id, **await _signing_input(request, ctx, body)}
  return _answer(await order_signing.restart_payment_signing(_op(ctx), input_), ctx)


@router.post("/payments/signing/{batch_id}/second-signature", summary="Start the second signatory's BankID", response_model=None)
@with_route_context("payment_signing.second_signature", require_write=True)
async def start_second_signature(request: Request, ctx: RouteContext, batch_id: str) -> Response:
  """For a signing the bank holds for the other signatory (awaiting_second_signer) at a bank that takes the second signature
  through the API. The poll route follows it as any signing."""
  try:
    body = await validate_body(request, SigningMethodSchema)
  except ValidationFailed as failed:
    return failed.response
  input_ = {"batchId": batch_id, **await _signing_input(request, ctx, body)}
  return _answer(await order_signing.start_second_signature(_op(ctx), input_), ctx)


@router.get("/payments/usage", summary="Get the month's bank payments against the plan", response_model=None)
@with_route_context("payments.usage")
async def get_usage(request: Request, ctx: RouteContext) -> Response:
  """?period=YYYY-MM, the current month without one (or with anything else)."""
  period = search_param(request, "period")
  return _data(await usage.get_bank_payments_usage(ctx.session, ctx.company_id, period if usage.is_usage_period(period) else None))


@router.get("/payments/verification", summary="Get whether the payment provider has verified the company", response_model=None)
@with_route_context("payments.verification_status")
async def get_verification(request: Request, ctx: RouteContext) -> Response:
  """?refresh=1 asks the provider even when the stored answer is fresh: the dialog's poll while a form is open."""
  refresh = search_param(request, "refresh") == "1"
  return _answer(await order_availability.get_company_payment_verification(_op(ctx), refresh=refresh), ctx)


async def _read_verification_body(request: Request) -> StartVerificationSchema | None:
  """The body is optional: an empty POST starts a form for the person at the screen. None for anything malformed."""
  raw = (await request.body()).decode("utf-8", errors="replace")
  if not js_trim(raw):
    return StartVerificationSchema()
  try:
    parsed = safe_parse(StartVerificationSchema, json_parse(raw))
  except ValueError:
    return None
  return parsed.data if parsed.success else None


@router.post("/payments/verification", summary="Create a link to the provider's verification form", response_model=None)
@with_route_context("payments.verification_start", require_write=True)
async def start_verification(request: Request, ctx: RouteContext) -> Response:
  """The link is valid 24 h. `{"handoff": true}` when it is for a firmatecknare: the state then reads awaiting_signatory."""
  body = await _read_verification_body(request)
  if body is None:
    return JSONResponse({"error": "Invalid JSON in request body", "type": "validation_error"}, status_code=400)
  return _answer(await order_availability.start_company_payment_verification(_op(ctx), handoff=body.handoff is True), ctx)
