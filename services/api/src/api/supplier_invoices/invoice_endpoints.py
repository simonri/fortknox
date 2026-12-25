"""The supplier-invoice collection and item routes: ports of src/app/api/supplier-invoices/route.ts and [id]/route.ts
(purchasing.api.01).

  GET    /supplier-invoices[?status=&supplier_id=]   the company's invoices with their supplier (id, name), the open
                                                     payment instruction of each and whether its attest holds it
  POST   /supplier-invoices                          register one (lib/supplier-invoices/create.ts)
  GET    /supplier-invoices/{id}                     one invoice with supplier, items, payments and credited_original
  PUT    /supplier-invoices/{id}                     edit an unsettled invoice's metadata (update_header.py)
  DELETE /supplier-invoices/{id}                     delete an unbooked invoice (lib/supplier-invoices/manage.ts)

The PostgREST embeds become correlated subqueries, each scoped to the invoice's company (the RLS the embed ran under).
"""

import datetime as dt
from typing import Any

from fastapi import Request
from sqlalchemy.exc import DBAPIError
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.agent import service as agent
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import pg_row, pg_value
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema, UpdateSupplierInvoiceSchema
from api.common.errors import UNDEFINED, error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.invoices.supplier_voucher_unlink import unlinkable_payment_ids
from api.supplier_invoices import create as create_service
from api.supplier_invoices import manage
from api.supplier_invoices.attest_hold import read_attest_hold
from api.supplier_invoices.attest_policy_read import invoice_facts
from api.supplier_invoices.lifecycle_stages import SETTLED_SUPPLIER_INVOICE_STATUSES, load_open_payment_instructions
from api.supplier_invoices.list_tabs import is_to_pay_in_list
from api.supplier_invoices.released_underlag import releases_its_underlag, releases_its_underlag_now
from api.supplier_invoices.reported_status import reported_status_filter
from api.supplier_invoices.router import router
from api.supplier_invoices.update_header import update_supplier_invoice_header
from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES

_SUPPLIER_SUMMARY = (
  "(SELECT json_build_object('id', s.id, 'name', s.name) FROM suppliers s WHERE s.id = si.supplier_id AND s.company_id = si.company_id) AS supplier"
)


def operation_context(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


@router.get("/supplier-invoices", summary="List supplier invoices", response_model=None)
@with_route_context("supplier_invoice.list")
async def list_supplier_invoices(request: Request, ctx: RouteContext) -> Response:
  status = request.query_params.get("status")
  supplier_id = request.query_params.get("supplier_id")
  where = ["si.company_id = :c"]
  params: dict[str, Any] = {"c": ctx.company_id}
  # Optional narrowing to one supplier: the supplier detail page only needs that supplier's invoices.
  if supplier_id:
    where.append("si.supplier_id = CAST(CAST(:s AS text) AS uuid)")
    params["s"] = supplier_id
  if status == "to_pay":
    # The statuses a payment may be made in; is_to_pay_in_list below decides.
    where.append("si.status = ANY(:payable) AND NOT si.auto_debit")
    params["payable"] = list(PAYABLE_SUPPLIER_INVOICE_STATUSES)
  elif status == "unsettled":
    # What the attest, to-pay and in-payment tabs and their counts are read from: the list paints from this read and the
    # settled history follows behind.
    where.append("NOT (si.status = ANY(:settled))")
    params["settled"] = list(SETTLED_SUPPLIER_INVOICE_STATUSES)
  elif status and status != "all":
    # approved and overdue are read from the attest mark and the due date, every other status as stored.
    condition, extra = reported_status_filter(status, alias="si")
    where.append(condition)
    params |= extra
  result = await attempt(
    ctx.session, f"SELECT si.*, {_SUPPLIER_SUMMARY} FROM supplier_invoices si WHERE {' AND '.join(where)} ORDER BY si.due_date ASC, si.id ASC", params
  )
  if result.error is not None:
    ctx.log.error("supplier_invoice list failed", error=str(result.error.orig))
    return error_response(result.error, ctx.log, request_id=ctx.request_id)

  # Each unsettled invoice carries the payment instruction that already covers it (crm#1243) and whether the attest policy
  # holds it back from payment.
  waits_for_attest = await read_attest_hold(ctx.session, ctx.company_id)
  unsettled = [str(r["id"]) for r in result.rows if r["status"] not in SETTLED_SUPPLIER_INVOICE_STATUSES]
  try:
    async with ctx.session.begin_nested():
      open_payments = await load_open_payment_instructions(ctx.session, ctx.company_id, unsettled)
  except DBAPIError as error:
    ctx.log.error("supplier_invoice list failed", error=str(error.orig))  # noqa: TRY400 -- the TS logged the error object, no stack
    return error_response(error, ctx.log, request_id=ctx.request_id)
  data = [
    {
      **pg_row(r),
      "open_payment": open_payments.get(str(r["id"])),
      "waits_for_attest": r["status"] not in SETTLED_SUPPLIER_INVOICE_STATUSES and waits_for_attest(invoice_facts(r)),
    }
    for r in result.rows
  ]
  if status == "to_pay":
    data = [r for r in data if is_to_pay_in_list(r)]
  return JSONResponse({"data": data})


@router.post("/supplier-invoices", summary="Register a supplier invoice", response_model=None)
@with_route_context("supplier_invoice.create", require_write=True)
async def create_supplier_invoice(request: Request, ctx: RouteContext) -> Response:
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, CreateSupplierInvoiceSchema, log=ctx.log, operation="supplier_invoice.create"))
  except ValidationFailed as failed:
    return failed.response

  # Every rule lives in the shared service, so this door and the v1 REST door register an invoice the same way.
  result = await create_service.create_supplier_invoice(ctx.session, ctx.company_id, ctx.user.id, ctx.log, body)
  if not result.ok:
    if result.error is not None:
      return error_response(result.error, ctx.log, request_id=ctx.request_id)
    return error_response_from_code(
      result.code or "SI_CREATE_FAILED", ctx.log, request_id=ctx.request_id, details=result.details if result.details is not None else UNDEFINED
    )
  if result.dry_run:
    # Unreachable: this door never asks for a dry run.
    return JSONResponse({"data": pg_value(result.preview)})

  payload: dict[str, Any] = {
    "data": {
      **(result.invoice or {}),
      "items": result.items,
      "registration_journal_entry_id": result.registration_journal_entry_id,
      "payment_journal_entry_id": result.payment_journal_entry_id,
      "expense_claim": result.expense_claim,
    }
  }
  if result.warnings:
    payload["warnings"] = [{"code": w["code"], "message": w["message_sv"]} for w in result.warnings]
  return JSONResponse(pg_value(payload))


@router.get("/supplier-invoices/{invoice_id}", summary="Get a supplier invoice", response_model=None)
@with_route_context("supplier_invoice.get")
async def get_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  result = await attempt(
    ctx.session,
    """SELECT si.*,
              (SELECT row_to_json(s) FROM suppliers s WHERE s.id = si.supplier_id AND s.company_id = si.company_id) AS supplier,
              COALESCE((SELECT json_agg(i) FROM supplier_invoice_items i WHERE i.supplier_invoice_id = si.id), '[]'::json) AS items,
              COALESCE((SELECT json_agg(p) FROM supplier_invoice_payments p
                         WHERE p.supplier_invoice_id = si.id AND p.company_id = si.company_id), '[]'::json) AS payments
         FROM supplier_invoices si WHERE si.id = CAST(CAST(:id AS text) AS uuid) AND si.company_id = :c""",
    {"id": invoice_id, "c": ctx.company_id},
  )
  if result.error is not None or result.first is None:
    return JSONResponse({"error": "Supplier invoice not found"}, status_code=404)
  invoice = pg_row(result.first)

  # The invoice a credit note reverses, fetched separately (a self-referencing embed).
  credited_original: dict[str, Any] | None = None
  if invoice.get("credited_invoice_id"):
    original = await attempt(
      ctx.session,
      "SELECT id, supplier_invoice_number, arrival_number FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = :c",
      {"id": str(invoice["credited_invoice_id"]), "c": ctx.company_id},
    )
    credited_original = pg_row(original.first) if original.first is not None else None

  # The payment rows that are a plain link to an existing verifikat, the kind "Koppla bort" takes back. A hint for the
  # page: the unlink decides.
  unlinkable = set(await unlinkable_payment_ids(ctx.session, ctx.company_id, invoice, invoice["payments"]))
  payments = [{**p, "can_unlink_voucher": True} if str(p["id"]) in unlinkable else p for p in invoice["payments"]]

  # A credited invoice's underlag can be registered again: the page starts from the inbox item it came from, while that
  # item still names this invoice. A hint: the conversion decides.
  register_again_item_id: str | None = None
  if releases_its_underlag(invoice) and await releases_its_underlag_now(ctx.session, ctx.company_id, invoice):
    item = await attempt(
      ctx.session,
      "SELECT id FROM invoice_inbox_items WHERE company_id = :c AND created_supplier_invoice_id = CAST(:id AS uuid) LIMIT 1",
      {"c": ctx.company_id, "id": invoice_id},
    )
    register_again_item_id = str(item.first["id"]) if item.first is not None else None
  return JSONResponse(
    {"data": {**invoice, "payments": payments, "credited_original": credited_original, "register_again_inbox_item_id": register_again_item_id}}
  )


@router.put("/supplier-invoices/{invoice_id}", summary="Update a supplier invoice", response_model=None)
@with_route_context("supplier_invoice.update", require_write=True)
async def update_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Edit the header of an unsettled supplier invoice; the rules are update_header.py's."""
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, UpdateSupplierInvoiceSchema))
  except ValidationFailed as failed:
    return failed.response
  patch = {key: str(value) if isinstance(value, dt.date) else value for key, value in body.items()}
  outcome = await update_supplier_invoice_header(operation_context(ctx), invoice_id, patch)
  if not outcome.ok:
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": pg_value(outcome.data)})


@router.delete("/supplier-invoices/{invoice_id}", summary="Delete an unbooked supplier invoice", response_model=None)
@with_route_context("supplier_invoice.delete", require_write=True)
async def delete_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Never a credit note, only unpaid states, no verifikat / payment / accrual / payment-batch row
  (lib/supplier-invoices/manage.ts, shared with v1 supplier-invoices.delete)."""
  outcome = await manage.delete_supplier_invoice(operation_context(ctx), invoice_id)
  if not outcome.ok:
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"success": True})
