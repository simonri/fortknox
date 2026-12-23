"""Supplier payment batch (betalfil) routes: ports of src/app/api/supplier-invoices/payment-batches/route.ts,
preview/route.ts, [id]/route.ts, [id]/cancel/route.ts and [id]/file/route.ts (purchasing.api.01).

  POST /supplier-invoices/payment-batches/preview      which selected invoices a batch would pay, and why not
  POST /supplier-invoices/payment-batches              create a batch (snapshots payee, reference, amount; books nothing)
  GET  /supplier-invoices/payment-batches              list batches with their derived settlement progress
  GET  /supplier-invoices/payment-batches/{id}         one batch with its items and the live invoice state
  POST /supplier-invoices/payment-batches/{id}/cancel  compare-and-set cancel of an active batch
  GET  /supplier-invoices/payment-batches/{id}/file    the payment file (stamps file_generated_at, download_count)

The rules live in api.transactions.payments.batch_operations / batch_service (banking.api.06), shared with v1 and MCP.
Creating a batch books nothing and settles nothing: settlement stays in mark-paid and bank matching.
"""

from typing import Any

from fastapi import Request
from sqlalchemy import text
from starlette.responses import JSONResponse, Response

from api.agent import service as agent_service
from api.bookkeeping.rows import pg_row, pg_value
from api.common.api_schemas.purchasing import CreateSupplierPaymentBatchSchema, PreviewSupplierPaymentBatchSchema, SupplierPaymentBatchListQuerySchema
from api.common.file_response import file_response
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import zod_output
from api.supplier_invoices.router import router
from api.transactions.payments import batch_operations
from api.transactions.payments.batch_service import batch_file_bytes, preview_supplier_payment_batch


def _ctx(ctx: RouteContext) -> batch_operations.PaymentBatchOperationContext:
  return batch_operations.PaymentBatchOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


@router.post("/supplier-invoices/payment-batches/preview", summary="Preview a supplier payment batch", response_model=None)
@with_route_context("supplier_invoice.payment_batch.preview", require_write=True)
async def preview_payment_batch(request: Request, ctx: RouteContext) -> Response:
  """Which of the selected invoices are eligible (per-line defaults, payee, reference, warnings), which are excluded
  and why, and whether the company's own bank details (the pain.001 debtor) are complete. The same evaluation as
  create, so the preview never promises what create would refuse. requireWrite matches create."""
  try:
    body = zod_output(await validate_body(request, PreviewSupplierPaymentBatchSchema, log=ctx.log, operation="supplier_invoice.payment_batch.preview"))
  except ValidationFailed as failed:
    return failed.response
  preview = await preview_supplier_payment_batch(ctx.session, ctx.company_id, {"ids": [str(i) for i in body["ids"]]})
  return JSONResponse({"data": pg_value(preview)})


@router.post("/supplier-invoices/payment-batches", summary="Create a supplier payment batch", response_model=None)
@with_route_context("supplier_invoice.payment_batch.create", require_write=True)
async def create_payment_batch(request: Request, ctx: RouteContext) -> Response:
  """Snapshot payee + reference + amount per invoice and mint the pain.001 MsgId. Books nothing, settles nothing; the
  client downloads the file from GET /payment-batches/{id}/file afterwards."""
  try:
    body = zod_output(await validate_body(request, CreateSupplierPaymentBatchSchema, log=ctx.log, operation="supplier_invoice.payment_batch.create"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await batch_operations.create_payment_batch(_ctx(ctx), body, dry_run=False)
  if not outcome.ok:
    return agent_service.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    raise RuntimeError("unreachable: create ran without a dry run")
  batch = outcome.data
  return JSONResponse(
    {
      "data": {
        "id": pg_value(batch["id"]),
        "msg_id": batch["msg_id"],
        "format": batch["format"],
        "total_amount": pg_value(batch["total_amount"]),
        "item_count": batch["item_count"],
        "created_at": pg_value(batch["created_at"]),
      }
    },
    status_code=201,
  )


@router.get("/supplier-invoices/payment-batches", summary="List supplier payment batches", response_model=None)
@with_route_context("supplier_invoice.payment_batch.list")
async def list_payment_batches(request: Request, ctx: RouteContext) -> Response:
  """Settlement progress is derived from the live invoice rows (never stored): settled = remaining_amount at or under
  the öre epsilon. Active (created) batches carry their member invoice ids, for the list page's "I betalfil" chips."""
  try:
    query: dict[str, Any] = zod_output(validate_query(request.query_params, SupplierPaymentBatchListQuerySchema))
  except ValidationFailed as failed:
    return failed.response
  status, limit, offset = query["status"], int(query["limit"]), int(query["offset"])

  where = "company_id = :c" + (" AND status = :status" if status != "all" else "")
  # The exact count lets the list offer "Ladda fler" only while older files remain; the id tiebreak keeps offset pages
  # from repeating or skipping a file created in the same instant as another.
  count = (
    await ctx.session.execute(text(f"SELECT count(*) FROM supplier_payment_batches WHERE {where}"), {"c": ctx.company_id, "status": status})
  ).scalar_one()
  rows = [
    dict(r)
    for r in (
      await ctx.session.execute(
        text(f"SELECT * FROM supplier_payment_batches WHERE {where} ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset"),
        {"c": ctx.company_id, "status": status, "limit": limit, "offset": offset},
      )
    ).mappings()
  ]
  progress = await batch_operations.load_batch_progress(ctx.session, ctx.company_id, [str(b["id"]) for b in rows])

  data = []
  for batch in rows:
    batch_id = str(batch["id"])
    out = {**pg_row(batch), "settled_count": progress.settled_counts.get(batch_id, 0)}
    if batch["status"] == "created":
      out["supplier_invoice_ids"] = progress.invoice_ids_by_batch.get(batch_id, [])
    data.append(out)
  return JSONResponse({"data": data, "count": count})


@router.get("/supplier-invoices/payment-batches/{batch_id}", summary="Get a supplier payment batch", response_model=None)
@with_route_context("supplier_invoice.payment_batch.get")
async def get_payment_batch(request: Request, ctx: RouteContext, batch_id: str) -> Response:
  """The batch row plus its items joined to the live invoice state (status + remaining)."""
  outcome = await batch_operations.get_payment_batch(_ctx(ctx), batch_id)
  if not outcome.ok:
    return agent_service.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": {**pg_row(outcome.data["batch"]), "items": pg_value(outcome.data["items"])}})


@router.post("/supplier-invoices/payment-batches/{batch_id}/cancel", summary="Cancel a supplier payment batch", response_model=None)
@with_route_context("supplier_invoice.payment_batch.cancel", require_write=True)
async def cancel_payment_batch(request: Request, ctx: RouteContext, batch_id: str) -> Response:
  """Compare-and-set on status='created': of two racing cancels exactly one wins, the other gets ALREADY_CANCELLED.
  A file already uploaded to the bank is not recalled by this."""
  outcome = await batch_operations.cancel_payment_batch(_ctx(ctx), batch_id, dry_run=False)
  if not outcome.ok:
    return agent_service.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    raise RuntimeError("unreachable: cancel ran without a dry run")
  return JSONResponse({"data": pg_value(outcome.data)})


@router.get("/supplier-invoices/payment-batches/{batch_id}/file", summary="Download a supplier payment batch file", response_model=None)
@with_route_context("supplier_invoice.payment_batch.file", require_write=True)
async def download_payment_batch_file(request: Request, ctx: RouteContext, batch_id: str) -> Response:
  """The file regenerates deterministically from the stored batch and item rows (msg_id and created_at were fixed at
  creation), so every download is byte-identical. requireWrite: the download stamps file_generated_at and bumps
  download_count. Per BFL the file is räkenskapsinformation for the payments it initiates."""
  outcome = await batch_operations.download_payment_batch_file(_ctx(ctx), batch_id)
  if not outcome.ok:
    return agent_service.session_failure_response(outcome, ctx.log, ctx.request_id)
  data = outcome.data
  # pain.001 as UTF-8, an LB file as the ISO 8859-1 bytes Bankgirot reads.
  return file_response(batch_file_bytes(data), filename=data["filename"], content_type=data["content_type"])
