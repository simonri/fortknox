# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Invoice routes (ports of src/app/api/invoices/**, invoicing.api.01), mounted at their paths minus /api:

  GET  /invoices/next-number              preview the next number of a document type
  GET  /invoices/peppol-failed            ids of invoices whose latest Peppol delivery failed
  GET  /invoices/{id}/rot-rut             the ROT/RUT personnummer masked server-side
  GET  /invoices/{id}/deliveries          minimized delivery metadata of an invoice
  POST /invoices/{id}/quote-status        record the customer's decision on a quote
  POST /invoices/{id}/finalize            number an unnumbered draft and emit invoice.created

ensureInitialized() has no counterpart: event handlers register at import (PLAN 4.5).
"""

import re
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping.rows import pg_error_message
from api.common.api_schemas.invoices import SetQuoteStatusSchema
from api.common.errors import error_response, error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS, private_no_store
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import uuid as zod_uuid
from api.common.zod import zod_output
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, event
from api.invoices.deduction_personnummer import masked_deduction_personnummer
from api.invoices.delivery_recipient_statuses import sanitize_delivery_recipient_statuses
from api.invoices.delivery_summaries import list_invoice_delivery_summaries
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.numbering import ensure_invoice_number, peek_next_invoice_number
from api.invoices.peppol_failed_invoices import list_peppol_failed_invoice_ids
from api.invoices.quote_status import format_quote_number
from api.invoices.rows import select_invoice_columns, select_invoice_with_customer_and_items, select_one

router = APIRouter(tags=["invoices"])

_ZOD_UUID: TypeAdapter[str] = TypeAdapter(Annotated[str, zod_uuid()])


def _json(data: Any, status_code: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code, headers=headers)


def _is_zod_uuid(value: str) -> bool:
  """z.string().uuid().safeParse(value).success."""
  try:
    _ZOD_UUID.validate_python(value)
  except ValidationError:
    return False
  return True


def _invalid_id(ctx: RouteContext) -> Response:
  return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"field": "id", "message": "Invoice id must be a UUID."})


# ── GET /invoices/next-number ────────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/next-number", summary="Preview the next invoice number", response_model=None)
@with_route_context("invoice.peek_next_number")
async def next_number(request: Request, ctx: RouteContext) -> Response:
  document_type = request.query_params.get("document_type", "invoice")
  if document_type not in ("invoice", "proforma", "delivery_note", "quote"):
    return JSONResponse({"error": "invalid document_type", "requestId": ctx.request_id}, status_code=400)

  # delivery_note has its own sequence (generate_delivery_note_number); the peek RPC only covers the invoice/proforma
  # F-series counter, so for delivery notes we return null and let the form skip the preview.
  if document_type == "delivery_note":
    return _json({"data": {"preview": None}})

  # Quotes are numbered at insert from company_settings.next_quote_number; preview it directly (same format as
  # generate_quote_number).
  if document_type == "quote":
    try:
      async with ctx.session.begin_nested():
        settings = await select_one(ctx.session, "SELECT next_quote_number FROM company_settings WHERE company_id = :c", {"c": ctx.company_id})
    except DBAPIError as e:
      ctx.log.error("next_quote_number read failed", error=repr(e))
      return error_response(e, ctx.log, request_id=ctx.request_id)
    upcoming = settings.get("next_quote_number") if settings else None
    return _json({"data": {"preview": format_quote_number(upcoming) if upcoming else None}})

  try:
    data = await peek_next_invoice_number(ctx.session, ctx.company_id, document_type)
  except Exception as e:
    ctx.log.error("peek_next_invoice_number failed", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return _json({"data": {"preview": data or None}})


# ── GET /invoices/peppol-failed ──────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/peppol-failed", summary="Invoices whose latest Peppol delivery failed", response_model=None)
@with_route_context("invoice.peppol.failed.list")
async def peppol_failed(ctx: RouteContext) -> Response:
  """Ids of the active company's invoices whose latest Peppol delivery failed, for the invoice list's
  "Peppol misslyckades" chip. One definition with the Att göra row, so the chips and the count agree."""
  invoice_ids = await list_peppol_failed_invoice_ids(ctx.session, ctx.company_id)
  return private_no_store(_json({"data": invoice_ids}))


# ── GET /invoices/{id}/rot-rut ───────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/rot-rut", summary="The invoice's masked ROT/RUT personnummer", response_model=None)
@with_route_context("invoice.rot_rut.read")
async def rot_rut(ctx: RouteContext, invoice_id: str) -> Response:
  """The display form of the invoice's ROT/RUT personnummer, `YYYYMMDD-XXXX`. The mask is computed here from the
  ciphertext, and the last four digits are not returned. Null when the invoice carries no personnummer or the stored
  value cannot be decrypted."""
  if not _is_zod_uuid(invoice_id):
    return _invalid_id(ctx)
  try:
    invoice = await select_invoice_columns(ctx.session, invoice_id, ctx.company_id, "i.id, i.deduction_personnummer_encrypted")
  except Exception as e:
    ctx.log.error("failed to load invoice for rot-rut read", error=repr(e), invoiceId=invoice_id)
    raise
  if invoice is None:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return _json({"data": {"deduction_personnummer_masked": masked_deduction_personnummer(invoice)}}, headers=PRIVATE_NO_STORE_HEADERS)


# ── GET /invoices/{id}/deliveries ────────────────────────────────────────────────────────────────────────────────

# Provider reason texts routinely quote the address that failed ("550 5.1.1 <anna@example.se>: user unknown"): keep
# the diagnostic value, drop the local part. The local part is matched by exclusion, so over-masking is the failure
# mode rather than a partial disclosure.
_ADDRESS_LOCAL_PART = re.compile(r'"[^"]*"@|[^\s<>()\[\],;:"@]+@')


def _mask_addresses_in_text(value: str | None) -> str | None:
  if not value:
    return None
  return _ADDRESS_LOCAL_PART.sub("***@", value)


def _mask_recipient_domain(address: str) -> str:
  separator = address.rfind("@")
  if separator <= 0 or separator == len(address) - 1:
    return "***"
  return f"***@{address[separator + 1 :]}"


@router.get("/invoices/{invoice_id}/deliveries", summary="Delivery history of an invoice", response_model=None)
@with_route_context("invoice.deliveries.list")
async def deliveries(ctx: RouteContext, invoice_id: str) -> Response:
  """Minimized delivery metadata. Exact message content, BCC recipients, provider identifiers, checksums and full
  recipient addresses stay server-side; returned addresses are masked again here as defense in depth."""
  if not _is_zod_uuid(invoice_id):
    return _invalid_id(ctx)
  try:
    async with ctx.session.begin_nested():
      invoice = await select_invoice_columns(ctx.session, invoice_id, ctx.company_id, "i.id")
  except DBAPIError:
    invoice = None
  if invoice is None:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  try:
    rows = await list_invoice_delivery_summaries(ctx.session, ctx.company_id, invoice_id)
  except Exception as e:
    ctx.log.error("failed to list invoice deliveries", error=repr(e), invoiceId=invoice_id)
    raise

  minimized = [
    {
      "id": d["id"],
      "channel": d["channel"],
      "status": d["status"],
      "to_addresses": [_mask_recipient_domain(a) for a in d["to_addresses"]],
      "cc_addresses": [_mask_recipient_domain(a) for a in d["cc_addresses"]],
      "provider": d["provider"],
      "provider_status": d["provider_status"],
      "provider_status_at": d["provider_status_at"],
      "provider_status_detail": _mask_addresses_in_text(d["provider_status_detail"]),
      "provider_recipient_statuses": sanitize_delivery_recipient_statuses(d["provider_recipient_statuses"]),
      "error_code": d["error_code"],
      "document_attachment_id": d["document_attachment_id"],
      "attachment_filename": d["attachment_filename"],
      "sent_at": d["sent_at"],
      "failed_at": d["failed_at"],
      "created_at": d["created_at"],
    }
    for d in rows
  ]
  return _json({"data": minimized}, headers=PRIVATE_NO_STORE_HEADERS)


# ── POST /invoices/{id}/quote-status ─────────────────────────────────────────────────────────────────────────────


@router.post("/invoices/{invoice_id}/quote-status", summary="Record the customer's decision on a quote", response_model=None)
@with_route_context("invoice.quote_status", require_write=True)
async def quote_status(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Open, accepted or declined. Any transition between the three is allowed until the quote has been converted to
  an invoice, after which the decision is locked. "expired" is never written: it is derived from valid_until.
  Accepting a quote past valid_until is permitted here; the UI asks first. A cancelled quote cannot be decided."""
  try:
    body = zod_output(await validate_body(request, SetQuoteStatusSchema, log=ctx.log, operation="invoice.quote_status"))
  except ValidationFailed as failed:
    return failed.response
  next_status = body["status"]
  next_valid_until = body.get("valid_until")

  quote: Any = None
  if is_uuid(invoice_id):  # PostgREST refused a malformed id (22P02): read as not found
    try:
      async with ctx.session.begin_nested():
        quote = (
          await ctx.session.execute(
            text("SELECT id, document_type, status, quote_status, quote_decided_at FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = :c"),
            {"id": invoice_id, "c": ctx.company_id},
          )
        ).first()
    except DBAPIError:
      quote = None
  if quote is None:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  if quote.document_type != "quote":
    return error_response_from_code("INVOICE_NOT_A_QUOTE", ctx.log, request_id=ctx.request_id, details={"documentType": quote.document_type})
  if quote.status == "cancelled":
    return error_response_from_code("INVOICE_QUOTE_NOT_DECIDABLE", ctx.log, request_id=ctx.request_id)

  try:
    async with ctx.session.begin_nested():
      converted = await select_one(
        ctx.session,
        "SELECT id, invoice_number FROM invoices WHERE company_id = :c AND converted_from_id = CAST(:id AS uuid) AND status <> 'cancelled' LIMIT 1",
        {"c": ctx.company_id, "id": invoice_id},
      )
  except DBAPIError as e:
    ctx.log.error("quote conversion lookup failed", error=repr(e), quoteId=invoice_id)
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if converted is not None:
    return error_response_from_code(
      "INVOICE_QUOTE_ALREADY_INVOICED", ctx.log, request_id=ctx.request_id, details={"invoiceId": converted["id"], "invoiceNumber": converted["invoice_number"]}
    )

  now = datetime.now(UTC)
  # Re-sending the same decision keeps its original timestamp.
  decided_at = None if next_status == "open" else ((quote.quote_decided_at or now) if next_status == quote.quote_status else now)
  # undefined is dropped by supabase-js: only a supplied date moves.
  valid_until_set = ", valid_until = CAST(:vu AS date)" if next_valid_until is not None else ""
  # Compare-and-set on what was just read: a conversion (which writes 'accepted') or a cancel that lands between the
  # checks above and this write turns it into a 0-row update instead of overwriting the newer state.
  try:
    async with ctx.session.begin_nested():
      updated = await select_one(
        ctx.session,
        f"""
          UPDATE invoices SET quote_status = :s, quote_decided_at = :d{valid_until_set}, updated_at = :now
          WHERE id = CAST(:id AS uuid) AND company_id = :c AND quote_status = :prev AND status <> 'cancelled'
          RETURNING id, invoice_number, document_type, status, quote_status, quote_decided_at, valid_until
        """,
        {"s": next_status, "d": decided_at, "vu": next_valid_until, "now": now, "id": invoice_id, "c": ctx.company_id, "prev": quote.quote_status},
      )
  except DBAPIError as e:
    message = pg_error_message(e)
    # trg_invoices_quote_decision_guard: a conversion landed between the read above and this write, so the decision
    # is locked in accepted.
    if "INVOICE_QUOTE_ALREADY_INVOICED" in message:
      return error_response_from_code("INVOICE_QUOTE_ALREADY_INVOICED", ctx.log, request_id=ctx.request_id)
    # Same guard: a live kundorder created from the quote locks it too.
    if "INVOICE_QUOTE_ALREADY_ORDERED" in message:
      return error_response_from_code("INVOICE_QUOTE_ALREADY_ORDERED", ctx.log, request_id=ctx.request_id)
    ctx.log.error("quote status update failed", error=repr(e), quoteId=invoice_id)
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if updated is None:
    return error_response_from_code("INVOICE_QUOTE_CHANGED_CONCURRENTLY", ctx.log, request_id=ctx.request_id)
  return _json({"data": updated})


# ── POST /invoices/{id}/finalize ─────────────────────────────────────────────────────────────────────────────────


@router.post("/invoices/{invoice_id}/finalize", summary="Finalize a draft invoice", response_model=None)
@with_route_context("invoice.finalize", require_write=True)
async def finalize(ctx: RouteContext, invoice_id: str) -> Response:
  """ "Granska och skapa": turns an unnumbered draft into a real, issued invoice: allocates the F-series number and
  emits invoice.created. After this the invoice can be sent or cancelled (makulerad), but no longer hard-deleted,
  because the number now belongs to the gap-free series (ML 17 kap 24§)."""
  try:
    async with ctx.session.begin_nested():
      invoice = await select_invoice_columns(
        ctx.session, invoice_id, ctx.company_id, "i.id, i.status, i.invoice_number, i.document_type, i.is_self_billed, i.customer_id"
      )
  except DBAPIError:
    invoice = None
  if invoice is None:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  # Only an unnumbered draft can be finalized. A null document_type means a plain invoice. Self-billed drafts are
  # counterparty documents (självfakturering) and must not be allocated an F-series number through this flow.
  doc_type = invoice["document_type"] or "invoice"
  if invoice["status"] != "draft" or invoice["invoice_number"] or doc_type != "invoice" or invoice["is_self_billed"]:
    return error_response_from_code("INVOICE_FINALIZE_NOT_DRAFT", ctx.log, request_id=ctx.request_id)

  # A number is only spent on an invoice with a buyer: a draft whose customer was deleted (crm#263) stays unnumbered.
  if invoice_lacks_customer(invoice):
    return error_response_from_code("INVOICE_CUSTOMER_MISSING", ctx.log, request_id=ctx.request_id)

  try:
    await ensure_invoice_number(ctx.session, ctx.company_id, invoice)
  except Exception as e:
    ctx.log.error("failed to assign invoice number on finalize", error=repr(e), invoiceId=invoice_id)
    return error_response_from_code("INVOICE_CREATE_NUMBER_ASSIGN_FAILED", ctx.log, request_id=ctx.request_id)

  # The number was already allocated, but without a complete payload invoice.created cannot be emitted: a 500 rather
  # than a 200 with a null body.
  try:
    async with ctx.session.begin_nested():
      complete = await select_invoice_with_customer_and_items(ctx.session, invoice_id)
  except DBAPIError as e:
    ctx.log.error("finalize: number allocated but invoice re-read failed; invoice.created not emitted", error=repr(e), invoiceId=invoice_id)
    complete = None
  if complete is None:
    return error_response_from_code("INVOICE_FINALIZE_INCOMPLETE", ctx.log, request_id=ctx.request_id)

  await event_bus.emit(event(InvoiceCreated(invoice=complete, company_id=str(ctx.company_id), user_id=str(ctx.user.id))), session=ctx.session)
  return _json({"data": complete})
