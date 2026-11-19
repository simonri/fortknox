"""The supplier-invoice collection and item routes: ports of src/app/api/supplier-invoices/route.ts and [id]/route.ts
(purchasing.api.01).

  GET    /supplier-invoices[?status=&supplier_id=]   the company's invoices with their supplier (id, name)
  POST   /supplier-invoices                          register one (lib/supplier-invoices/create.ts)
  GET    /supplier-invoices/{id}                     one invoice with supplier, items, payments and credited_original
  PUT    /supplier-invoices/{id}                     edit an unsettled invoice's metadata
  DELETE /supplier-invoices/{id}                     delete an unbooked invoice (lib/supplier-invoices/manage.ts)

The PostgREST embeds become correlated subqueries, each scoped to the invoice's company (the RLS the embed ran under).
"""

from typing import Any

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.agent import service as agent
from api.bookkeeping.engine import get_swedish_local_date
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import pg_row, pg_value
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema, UpdateSupplierInvoiceSchema
from api.common.error_messages import get_error_message
from api.common.errors import UNDEFINED, error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.supplier_invoices import create as create_service
from api.supplier_invoices import manage
from api.supplier_invoices.lifecycle import (
  find_changed_verifikat_fields,
  find_locked_verifikat_fields,
  is_unsettled_supplier_invoice_status,
  resolve_unsettled_status,
)
from api.supplier_invoices.router import router
from api.supplier_invoices.rows import update_rows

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
  if status and status != "all":
    if status == "to_pay":
      where.append("si.status IN ('approved', 'overdue')")
    else:
      where.append("si.status = :status")
      params["status"] = status
  result = await attempt(
    ctx.session, f"SELECT si.*, {_SUPPLIER_SUMMARY} FROM supplier_invoices si WHERE {' AND '.join(where)} ORDER BY si.due_date ASC", params
  )
  if result.error is not None:
    ctx.log.error("supplier_invoice list failed", error=str(result.error.orig))
    return error_response(result.error, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": [pg_row(r) for r in result.rows]})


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
  return JSONResponse({"data": {**invoice, "credited_original": credited_original}})


@router.put("/supplier-invoices/{invoice_id}", summary="Update a supplier invoice", response_model=None)
@with_route_context("supplier_invoice.update", require_write=True)
async def update_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Editing is allowed while the invoice is unsettled ('overdue' included, #1206). The body only carries metadata;
  the two fields that reach a posted verifikat (invoice_date, supplier_invoice_number) are refused once it is posted
  (#1230)."""
  found = await attempt(
    ctx.session,
    """SELECT status, due_date, remaining_amount, is_credit_note, approved_at, invoice_date, supplier_invoice_number, registration_journal_entry_id
         FROM supplier_invoices WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c""",
    {"id": invoice_id, "c": ctx.company_id},
  )
  if found.first is None:
    return JSONResponse({"error": "Not found"}, status_code=404)
  existing = pg_row(found.first)

  if not is_unsettled_supplier_invoice_status(existing["status"]):
    return error_response_from_code("SI_EDIT_INVALID_STATUS", ctx.log, request_id=ctx.request_id, details={"currentStatus": existing["status"]})

  try:
    body: dict[str, Any] = zod_output(await validate_body(request, UpdateSupplierInvoiceSchema))
  except ValidationFailed as failed:
    return failed.response

  locked_fields = find_locked_verifikat_fields(body, existing)
  if locked_fields:
    return error_response_from_code(
      "SI_EDIT_VERIFIKAT_LOCKED",
      ctx.log,
      request_id=ctx.request_id,
      details={"fields": locked_fields, "journalEntryId": existing["registration_journal_entry_id"]},
    )

  # Unbooked, but the update moves a verifikat-critical field: the write stays conditional on the invoice being
  # unbooked.
  moves_verifikat_fields = len(find_changed_verifikat_fields(body, existing)) > 0

  # Keep the overdue label in step with the due date this update lands on.
  resting_status = resolve_unsettled_status(
    {
      "due_date": body.get("due_date") or existing["due_date"],
      "remaining_amount": existing["remaining_amount"],
      "is_credit_note": existing.get("is_credit_note"),
      "approved_at": existing.get("approved_at"),
    },
    get_swedish_local_date(),
  )
  rewrites_status = resting_status != existing["status"]

  values = {k: (str(v) if k.endswith("_date") and v is not None and v != "" else v) for k, v in body.items()}
  if rewrites_status:
    values["status"] = resting_status
  where = "id = CAST(:id AS uuid) AND company_id = :c"
  params: dict[str, Any] = {"id": invoice_id, "c": ctx.company_id}
  if moves_verifikat_fields:
    # A registration entry posted between the lock check and this write turns into zero matched rows.
    where += " AND registration_journal_entry_id IS NULL"
  if rewrites_status:
    # Compare-and-swap on the three inputs the status was derived from.
    where += " AND status = :prev_status AND due_date = CAST(CAST(:prev_due AS text) AS date)"
    params["prev_status"] = existing["status"]
    params["prev_due"] = existing["due_date"]
    if existing.get("approved_at"):
      where += " AND approved_at = CAST(CAST(:prev_approved AS text) AS timestamptz)"
      params["prev_approved"] = existing["approved_at"]
    else:
      where += " AND approved_at IS NULL"

  updated = await update_rows(ctx.session, "supplier_invoices", values, where, params)
  if updated.error is not None:
    return JSONResponse({"error": get_error_message(updated.error)}, status_code=500)
  if updated.first is None:
    return error_response_from_code(
      "SI_EDIT_CONFLICT",
      ctx.log,
      request_id=ctx.request_id,
      details={"expectedStatus": existing["status"], "expectedDueDate": existing["due_date"]},
    )
  return JSONResponse({"data": pg_row(updated.first)})


@router.delete("/supplier-invoices/{invoice_id}", summary="Delete an unbooked supplier invoice", response_model=None)
@with_route_context("supplier_invoice.delete", require_write=True)
async def delete_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Never a credit note, only unpaid states, no verifikat / payment / accrual / payment-batch row
  (lib/supplier-invoices/manage.ts, shared with v1 supplier-invoices.delete)."""
  outcome = await manage.delete_supplier_invoice(operation_context(ctx), invoice_id)
  if not outcome.ok:
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"success": True})
