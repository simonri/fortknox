"""The supplier-invoice verbs: ports of src/app/api/supplier-invoices/[id]/approve, bank-entered, book, credit,
uncredit and items/[itemId] (purchasing.api.01).

  POST  /supplier-invoices/{id}/approve              attest an unsettled invoice
  POST  /supplier-invoices/{id}/bank-entered         the "Inlagd i banken" mark (manage.py)
  POST  /supplier-invoices/{id}/book                 the deferred "Bokför" step (book_service.py)
  POST  /supplier-invoices/{id}/credit               "Kreditera" (credit.py)
  POST  /supplier-invoices/{id}/uncredit             "Ångra kreditering" (manage.py)
  PATCH /supplier-invoices/{id}/items/{item_id}      move a line to another account (item_account.py)
"""

import datetime as dt
import json
from dataclasses import replace
from typing import Any

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.agent import service as agent
from api.bookkeeping.engine import get_swedish_local_date
from api.bookkeeping.rows import pg_row, pg_value
from api.common.api_schemas.purchasing import SupplierInvoiceBankEnteredSchema, SupplierInvoiceItemAccountSchema
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import safe_parse, zod_output
from api.events.bus import event_bus
from api.events.types import SupplierInvoiceApproved, event
from api.supplier_invoices import book_service, credit, item_account, manage
from api.supplier_invoices.invoice_endpoints import operation_context
from api.supplier_invoices.lifecycle import can_approve_supplier_invoice, resolve_unsettled_status
from api.supplier_invoices.router import router
from api.supplier_invoices.rows import update_rows


def _warnings(outcome: Any) -> dict[str, Any]:
  warnings = [{"code": w["code"], "message": w["message_sv"]} for w in (outcome.warnings or [])]
  return {"warnings": warnings} if warnings else {}


@router.post("/supplier-invoices/{invoice_id}/approve", summary="Approve a supplier invoice", response_model=None)
@with_route_context("supplier_invoice.approve", require_write=True)
async def approve_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  found = await attempt(
    ctx.session, "SELECT * FROM supplier_invoices WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": invoice_id, "c": ctx.company_id}
  )
  if found.first is None:
    return error_response_from_code("SI_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  invoice = pg_row(found.first)

  # 'overdue' is approvable too (#1206); approved_at, not the status, makes approval idempotent.
  if not can_approve_supplier_invoice(invoice):
    return error_response_from_code("SI_APPROVE_NOT_REGISTERED", ctx.log, request_id=ctx.request_id, details={"currentStatus": invoice["status"]})

  # An attested invoice that is past due stays labelled 'overdue'.
  approved_at = dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
  status = resolve_unsettled_status({**invoice, "approved_at": approved_at}, get_swedish_local_date())
  # Optimistic concurrency on the pre-approval state: two concurrent approvals cannot both write and both emit.
  result = await update_rows(
    ctx.session,
    "supplier_invoices",
    {"status": status, "approved_at": approved_at},
    "id = CAST(:id AS uuid) AND company_id = :c AND status IN ('registered', 'overdue') AND approved_at IS NULL",
    {"id": invoice_id, "c": ctx.company_id},
  )
  if result.error is not None:
    ctx.log.error("supplier_invoice update to approved failed", error=str(result.error.orig))
    return error_response_from_code("SI_APPROVE_UPDATE_FAILED", ctx.log, request_id=ctx.request_id)
  if result.first is None:
    # Lost the race: another approval (or a status change) landed first.
    return error_response_from_code("SI_APPROVE_NOT_REGISTERED", ctx.log, request_id=ctx.request_id, details={"reason": "race"})
  data = pg_row(result.first)

  # Non-blocking: the registration entry is created by the supplier-invoice handler bound to this event.
  try:
    await event_bus.emit(event(SupplierInvoiceApproved(supplier_invoice=data, company_id=str(ctx.company_id), user_id=str(ctx.user.id))), session=ctx.session)
  except Exception as err:
    ctx.log.warning("supplier_invoice.approved event emission failed", error=str(err))
  return JSONResponse({"data": data})


@router.post("/supplier-invoices/{invoice_id}/bank-entered", summary="Mark a supplier invoice as entered in the bank", response_model=None)
@with_route_context("supplier_invoice.bank_entered", require_write=True)
async def supplier_invoice_bank_entered(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """A mark, not a payment: it books nothing and moves no amount or status; the clear_supplier_invoice_bank_entered
  trigger drops it when a payment lands."""
  op_log = ctx.log.bind(supplierInvoiceId=invoice_id)
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, SupplierInvoiceBankEnteredSchema, log=op_log, operation="supplier_invoice.bank_entered"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await manage.set_supplier_invoice_bank_entered(replace(operation_context(ctx), log=op_log), invoice_id, body["entered"])
  if not outcome.ok:
    return agent.session_failure_response(outcome, op_log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": pg_value(outcome.preview)})
  return JSONResponse({"data": pg_value(outcome.data)})


@router.post("/supplier-invoices/{invoice_id}/book", summary="Book a deferred supplier invoice", response_model=None)
@with_route_context("supplier_invoice.book", require_write=True)
async def book_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """The explicit "Bokför" step for companies with defer_invoice_booking (#967)."""
  outcome = await book_service.book_supplier_invoice(operation_context(ctx), invoice_id)
  if not outcome.ok:
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": pg_value(outcome.preview)})
  return JSONResponse(pg_value({"data": outcome.data["supplier_invoice"], "journal_entry_id": outcome.data["journal_entry_id"], **_warnings(outcome)}))


@router.post("/supplier-invoices/{invoice_id}/credit", summary="Credit a supplier invoice", response_model=None)
@with_route_context("supplier_invoice.credit", require_write=True)
async def credit_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """The body is optional. Empty, the credit note is dated today and numbered KREDIT-<original>; with inbox_item_id the
  credit takes that document's date, number and file (#2980)."""
  raw: Any = {}
  try:
    body_text = (await request.body()).decode("utf-8")
    if body_text.strip():
      raw = json.loads(body_text)
  except (ValueError, UnicodeDecodeError):
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"field": "body", "message": "Body is not valid JSON."})
  parsed = safe_parse(credit.CreditSupplierInvoiceInputSchema, raw if raw is not None else {})
  if not parsed.success:
    issues = [{"field": ".".join(str(p) for p in issue.path), "message": issue.message} for issue in parsed.error.issues]
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"issues": issues})
  outcome = await credit.credit_supplier_invoice(
    replace(operation_context(ctx), log=ctx.log.bind(supplierInvoiceId=invoice_id)),
    invoice_id,
    zod_output(parsed.data),
  )
  if not outcome.ok:
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": pg_value(outcome.preview)})
  # Response shape predates the service: the credit note row, its verifikat and any non-blocking warnings.
  return JSONResponse(pg_value({"data": outcome.data["credit_note"], "journal_entry_id": outcome.data["journal_entry_id"], **_warnings(outcome)}))


@router.post("/supplier-invoices/{invoice_id}/uncredit", summary="Undo a supplier invoice credit", response_model=None)
@with_route_context("supplier_invoice.uncredit", require_write=True)
async def uncredit_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  outcome = await manage.uncredit_supplier_invoice(operation_context(ctx), invoice_id)
  if not outcome.ok:
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": pg_value(outcome.preview)})
  # Idempotent no-op on an invoice that is not credited: the bare row, as before.
  if not outcome.data["changed"]:
    return JSONResponse({"data": pg_value(outcome.data["supplier_invoice"])})
  return JSONResponse(pg_value({"data": outcome.data["supplier_invoice"], "reversal_entry_id": outcome.data["reversal_entry_id"]}))


@router.patch("/supplier-invoices/{invoice_id}/items/{item_id}", summary="Move a supplier invoice line to another account", response_model=None)
@with_route_context("supplier_invoice.item.account", require_write=True)
async def move_supplier_invoice_item_account(request: Request, ctx: RouteContext, invoice_id: str, item_id: str) -> Response:
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, SupplierInvoiceItemAccountSchema, log=ctx.log, operation="supplier_invoice.item.account"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await item_account.move_supplier_invoice_item_account(operation_context(ctx), invoice_id, item_id, body["account_number"])
  if not outcome.ok:
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": pg_value(outcome.preview)})
  return JSONResponse({"data": pg_value(outcome.data)})
