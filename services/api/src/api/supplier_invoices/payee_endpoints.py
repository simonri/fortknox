"""What a supplier invoice's payment is held for: ports of src/app/api/supplier-invoices/[id]/payee, payee-alerts and
bank-held-payments (purchasing.api.07), over banking's payee_alerts and order_signed_payment.

  GET  /supplier-invoices/{id}/payee            the account the invoice states against the supplier card
  POST /supplier-invoices/{id}/payee            a person approves that account, or rejects it
  GET  /supplier-invoices/payee-alerts          the unpaid invoices whose stated bank details hold their payment
  GET  /supplier-invoices/bank-held-payments    what the bank already holds for some invoices
"""

from typing import Annotated, Any, Literal

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent import service as agent
from api.auth.read_in_slices import ID_READ_CHUNK
from api.bookkeeping.rows import pg_value
from api.common.errors import error_response_from_code
from api.common.invariants.uuid import UUID_RE, is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZodModel, ZString, js_trim, max_len, min_len, regex, safe_parse, trim, zod_output
from api.supplier_invoices.router import router
from api.transactions.operation_context import OperationContext
from api.transactions.payments import order_signed_payment, payee_alerts


@router.get("/supplier-invoices/{invoice_id}/payee", summary="The account a supplier invoice states", response_model=None)
@with_route_context("supplier_invoice.payee")
async def get_invoice_payee(ctx: RouteContext, invoice_id: str) -> Response:
  """The account the invoice states against the supplier card, and whether a person must decide on it."""
  view = await payee_alerts.read_invoice_payee(ctx.session, ctx.company_id, invoice_id) if is_uuid(invoice_id) else None
  if view is None:
    return error_response_from_code("SI_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": pg_value(view)})


class PayeeDecisionBody(ZodModel):
  """`update_supplier_card`, on a confirm only: make the account the supplier card's payment account. Defaults to true."""

  decision: Literal["confirmed", "rejected"]
  update_supplier_card: bool = OMIT
  note: Annotated[ZString, trim(), max_len(500)] = OMIT


@router.post("/supplier-invoices/{invoice_id}/payee", summary="Decide on the account a supplier invoice states", response_model=None)
@with_route_context("supplier_invoice.payee_decision", require_write=True)
async def decide_invoice_payee(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """A person approves the account the invoice states (covering later invoices of the supplier with it, and by default
  putting it on the supplier card) or rejects it (payment stays held)."""
  if not is_uuid(invoice_id):
    return error_response_from_code("SI_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, PayeeDecisionBody))
  except ValidationFailed as failed:
    return failed.response
  outcome = await payee_alerts.decide_supplier_payee(
    OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log),
    invoice_id,
    body["decision"],
    update_supplier_card=body.get("update_supplier_card"),
    note=body.get("note"),
  )
  if not outcome.ok:
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": pg_value(outcome.preview if outcome.dry_run else outcome.data)})


@router.get("/supplier-invoices/payee-alerts", summary="Supplier invoices whose bank details hold their payment", response_model=None)
@with_route_context("supplier_invoice.payee_alerts")
async def list_payee_alerts(ctx: RouteContext) -> Response:
  """The unpaid supplier invoices whose stated bank details hold their payment back (unconfirmed or rejected), for the
  "Nya bankuppgifter" marker on the invoice and payment lists."""
  rows = await payee_alerts.list_supplier_payee_alerts(ctx.session, ctx.company_id)
  return JSONResponse({"data": [{key: row[key] for key in ("supplier_invoice_id", "alert", "hold")} for row in rows]})


class BankHeldPaymentsQuery(ZodModel):
  ids: Annotated[list[Annotated[ZString, regex(UUID_RE, ignore_case=True)]], min_len(1), max_len(ID_READ_CHUNK)]
  via: Literal["bank_row", "other"]


@router.get("/supplier-invoices/bank-held-payments", summary="What the bank holds for supplier invoices", response_model=None)
@with_route_context("supplier_invoice.bank_held_payments")
async def get_bank_held_payments(request: Request, ctx: RouteContext) -> Response:
  """`?ids=a,b&via=bank_row|other`: what the bank holds for these supplier invoices (Betala via banken), as a dialog says
  it before its confirm: one warning per payment order the bank holds, naming the order and the invoice, or one saying
  that the check could not run. A warning, never a refusal. At most ID_READ_CHUNK ids, which a gateway takes in a URL: a
  dialog with more asks in slices."""
  query = request.query_params
  ids = [part for raw in (query.get("ids") or "").split(",") if (part := js_trim(raw))]
  parsed = safe_parse(BankHeldPaymentsQuery, {"ids": ids, **({"via": query["via"]} if "via" in query else {})})
  if parsed.error is not None:
    issue = parsed.error.issues[0]
    details = {"field": str(issue.path[0]) if issue.path else "ids", "message": issue.message}
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details=details)

  check = await order_signed_payment.check_bank_held_payments(ctx.session, ctx.company_id, parsed.data.ids, parsed.data.via)
  if check.failed:
    ctx.log.warning("bank payment orders could not be read", error=str(check.error))
  return JSONResponse({"data": pg_value({"warnings": check.warnings, "failed": check.failed})})
