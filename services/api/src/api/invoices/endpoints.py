# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Invoice routes (ports of src/app/api/invoices/**, invoicing.api.01), mounted at their paths minus /api:

  GET  /invoices/next-number              preview the next number of a document type
  GET  /invoices/peppol-failed            ids of invoices whose latest Peppol delivery failed
  GET  /invoices/{id}/rot-rut             the ROT/RUT personnummer masked server-side
  GET  /invoices/{id}/deliveries          minimized delivery metadata of an invoice
  POST /invoices/{id}/quote-status        record the customer's decision on a quote
  POST /invoices/{id}/finalize            number an unnumbered draft and emit invoice.created
  POST /invoices/{id}/refresh-exchange-rate   fill in an unbooked foreign invoice's taxable-event rate
  POST /invoices/{id}/convert             proforma or quote -> invoice
  PATCH  /invoices/{id}                   edit a draft in place (header + lines)
  DELETE /invoices/{id}                   hard delete an unnumbered draft, makulera a numbered one
  POST /invoices/{id}/convert-to-order    proforma or quote -> draft kundorder
  GET  /invoices/{id}/voucher-candidates  posted verifikat that could be the invoice's payment
  POST /invoices/{id}/link-to-voucher     mark the invoice paid by an existing verifikat

ensureInitialized() has no counterpart: event handlers register at import (PLAN 4.5).
"""

import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping import period_service
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.api_schemas.banking import LinkInvoiceToVoucherSchema, VoucherCandidatesQuerySchema
from api.common.api_schemas.invoices import ConvertQuotePartSchema, SetQuoteStatusSchema, UpdateInvoiceSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS, private_no_store
from api.common.invariants.uuid import is_uuid
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import js_trim, safe_parse, zod_output
from api.common.zod import uuid as zod_uuid
from api.companies.invoice_number_series import format_series_number, read_invoice_series
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, event
from api.invoices import build_invoice_write, convert_to_invoice, drafts, payee, voucher_matching
from api.invoices.cancel_quote_or_proforma import cancel_quote_or_proforma
from api.invoices.deduction_personnummer import masked_deduction_personnummer
from api.invoices.delivery_recipient_statuses import sanitize_delivery_recipient_statuses
from api.invoices.delivery_summaries import list_invoice_delivery_summaries
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.matchable_statuses import MATCHABLE_INVOICE_STATUSES
from api.invoices.numbering import ensure_invoice_number, invoice_numbering_failure
from api.invoices.peppol_failed_invoices import list_peppol_failed_invoice_ids
from api.invoices.quote_partial_invoice import QuoteInvoicePart
from api.invoices.quote_status import format_quote_number
from api.invoices.rows import select_invoice_columns, select_invoice_with_customer_and_items, select_one
from api.invoices.voucher_label import parse_voucher_number
from api.money import Number, from_double, to_double
from api.onboarding import service as onboarding_service
from api.sales_orders.convert import convert_to_sales_order
from api.sales_orders.result import service_failure_response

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
async def preview_next_invoice_number(request: Request, ctx: RouteContext) -> Response:
  document_type = request.query_params.get("document_type", "invoice")
  if document_type not in ("invoice", "proforma", "delivery_note", "quote"):
    return JSONResponse({"error": "invalid document_type", "requestId": ctx.request_id}, status_code=400)

  # delivery_note has its own sequence (generate_delivery_note_number), which the series status does not cover, so for
  # delivery notes we return null and let the form skip the preview.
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

  # The invoices decide where the series stands. When a higher number already exists, nothing can be issued until the
  # company says where the series continues: the confirm offers continue_number, the lowest number that continues it.
  try:
    series = await read_invoice_series(ctx.session, ctx.company_id, document_type="proforma" if document_type == "proforma" else "invoice")
  except Exception as e:
    ctx.log.error("invoice_number_series_status failed", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)

  if series and series["behind"] and series["highest_number"] is not None:
    return _json(
      {
        "data": {
          "preview": None,
          "behind": True,
          "highest_number": format_series_number(series["prefix"], series["highest_number"]),
          "first_allowed": series["first_allowed"],
          "continue_number": format_series_number(series["prefix"], series["first_allowed"]),
        }
      }
    )
  return _json({"data": {"preview": series["next_number"] if series else None, "behind": False}})


# ── GET /invoices/peppol-failed ──────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/peppol-failed", summary="Invoices whose latest Peppol delivery failed", response_model=None)
@with_route_context("invoice.peppol.failed.list")
async def list_peppol_failed_invoices(ctx: RouteContext) -> Response:
  """Ids of the active company's invoices whose latest Peppol delivery failed, for the invoice list's
  "Peppol misslyckades" chip. One definition with the Att göra row, so the chips and the count agree."""
  invoice_ids = await list_peppol_failed_invoice_ids(ctx.session, ctx.company_id)
  return private_no_store(_json({"data": invoice_ids}))


# ── GET /invoices/{id}/rot-rut ───────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/rot-rut", summary="The invoice's masked ROT/RUT personnummer", response_model=None)
@with_route_context("invoice.rot_rut.read")
async def get_invoice_rot_rut(ctx: RouteContext, invoice_id: str) -> Response:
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
async def list_invoice_deliveries(ctx: RouteContext, invoice_id: str) -> Response:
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
async def set_quote_status(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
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
async def finalize_invoice(ctx: RouteContext, invoice_id: str) -> Response:
  """ "Granska och skapa": turns an unnumbered draft into a real, issued invoice: allocates the F-series number and
  emits invoice.created. After this the invoice can be sent or cancelled (makulerad), but no longer hard-deleted,
  because the number now belongs to the gap-free series (ML 17 kap 24§)."""
  try:
    async with ctx.session.begin_nested():
      invoice = await select_invoice_columns(
        ctx.session,
        invoice_id,
        ctx.company_id,
        "i.id, i.status, i.invoice_number, i.document_type, i.is_self_billed, i.customer_id, i.credited_invoice_id, i.total",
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

  # An F-number is not a credit note's: one issued in-app has its own number from the start, and one imported without a
  # link has no original to name (ML 17 kap 22 §), so it would hold a number no door can issue.
  if is_credit_note_document(invoice):
    return error_response_from_code("INVOICE_CREDIT_NOTE_NOT_ISSUABLE", ctx.log, request_id=ctx.request_id)

  # A number is only spent on an invoice with a buyer: a draft whose customer was deleted (crm#263) stays unnumbered.
  if invoice_lacks_customer(invoice):
    return error_response_from_code("INVOICE_CUSTOMER_MISSING", ctx.log, request_id=ctx.request_id)

  try:
    await ensure_invoice_number(ctx.session, ctx.company_id, invoice)
  except Exception as e:
    # A series refusal used up nothing and leaves the draft unnumbered: the company sets where its series continues.
    ctx.log.error("failed to assign invoice number on finalize", error=repr(e), invoiceId=invoice_id)
    return invoice_numbering_failure(e, "INVOICE_CREATE_NUMBER_ASSIGN_FAILED").response(ctx.log, ctx.request_id)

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


# ── POST /invoices/{id}/refresh-exchange-rate ────────────────────────────────────────────────────────────────────

_FX_COLUMNS = ", ".join(
  f"i.{c}"
  for c in (
    "id",
    "status",
    "currency",
    "invoice_date",
    "delivery_date",
    "subtotal",
    "vat_amount",
    "total",
    "exchange_rate",
    "exchange_rate_date",
    "subtotal_sek",
    "vat_amount_sek",
    "total_sek",
    "journal_entry_id",
  )
)


async def _entries_for_source(ctx: RouteContext, invoice_id: str) -> list[dict[str, Any]]:
  rows = await ctx.session.execute(
    text("SELECT id, voucher_series, voucher_number FROM journal_entries WHERE company_id = :c AND source_id = CAST(:id AS uuid) LIMIT 1"),
    {"c": ctx.company_id, "id": invoice_id},
  )
  return [{"id": str(r.id), "voucher_series": r.voucher_series, "voucher_number": r.voucher_number} for r in rows]


@router.post("/invoices/{invoice_id}/refresh-exchange-rate", summary="Refresh an unbooked invoice's exchange rate", response_model=None)
@with_route_context("invoice.refreshExchangeRate", require_write=True)
async def refresh_invoice_exchange_rate(ctx: RouteContext, invoice_id: str) -> Response:
  """Repair path for a foreign-currency invoice whose SEK conversion is missing or was stamped from the wrong day's
  rate. Changes only exchange_rate, exchange_rate_date and the three *_sek columns; the invoice's own currency
  amounts are never touched. The rate is the one at the taxable event (ML 8 kap 21-23 §): delivery_date when set,
  otherwise invoice_date. Booked invoices are refused, never re-rated (BFL 5 kap 5 §: storno or inline rättelse)."""
  # Defense in depth: a malformed id would otherwise reach Postgres as an invalid uuid literal (22P02).
  if not is_uuid(invoice_id):
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"field": "id", "reason": "not_a_uuid"})

  # Riksbanken is a gated external service in the sandbox.
  blocked = await onboarding_service.guard_sandbox(ctx.session, ctx.company_id)
  if blocked:
    return blocked

  # The *_sek columns are projected solely so the post-update compensation below can restore the exact prior values
  # if a concurrent booking wins.
  try:
    async with ctx.session.begin_nested():
      invoice = await select_invoice_columns(ctx.session, invoice_id, ctx.company_id, _FX_COLUMNS)
  except DBAPIError:
    invoice = None
  if invoice is None:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  # A SEK invoice has no conversion to repair.
  if invoice["currency"] == "SEK":
    return _json({"data": invoice})

  # Guard 1: already booked → the SEK values live in a verifikat. journal_entries by source_id is the authoritative
  # check (older booked rows can still carry a NULL journal_entry_id).
  if invoice["journal_entry_id"]:
    return error_response_from_code(
      "INVOICE_FX_REFRESH_BOOKED", ctx.log, request_id=ctx.request_id, details={"invoice_id": invoice_id, "journal_entry_id": invoice["journal_entry_id"]}
    )
  try:
    async with ctx.session.begin_nested():
      linked = await _entries_for_source(ctx, invoice_id)
  except DBAPIError as e:
    # Fail closed: an unknown booking state must not authorise a re-rate.
    ctx.log.error("invoice fx refresh: journal entry lookup failed", error=repr(e), invoiceId=invoice_id)
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if linked:
    return error_response_from_code(
      "INVOICE_FX_REFRESH_BOOKED", ctx.log, request_id=ctx.request_id, details={"invoice_id": invoice_id, "journal_entry_id": linked[0]["id"]}
    )

  # Guard 2: period locks. The invoice's verifikat is dated invoice_date; resolve_period_status_for_date fails CLOSED.
  period_status = await period_service.resolve_period_status_for_date(ctx.session, ctx.company_id, invoice["invoice_date"])
  if period_status.status != "open":
    return error_response_from_code(
      "INVOICE_FX_REFRESH_PERIOD_LOCKED",
      ctx.log,
      request_id=ctx.request_id,
      details={
        "invoice_id": invoice_id,
        "date": invoice["invoice_date"],
        "period_status": period_status.status,
        "lock_date": period_status.lock_date,
        "lookup_failed": period_status.lookup_failed or False,
      },
    )

  rate_date = invoice["delivery_date"] or invoice["invoice_date"]
  rate = await riksbanken.fetch_exchange_rate(invoice["currency"], rate_date, ctx.session)
  if not rate:
    return error_response_from_code(
      "INVOICE_FX_REFRESH_RATE_UNAVAILABLE",
      ctx.log,
      request_id=ctx.request_id,
      details={"invoice_id": invoice_id, "currency": invoice["currency"], "date": rate_date},
    )

  rate_value = to_double(rate["rate"])
  # Idempotent: nothing to write when the stored rate already is the taxable-event rate.
  stored_rate = invoice["exchange_rate"]
  if stored_rate is not None and to_double(stored_rate) == rate_value and invoice["exchange_rate_date"] == rate["date"]:
    return _json({"data": invoice})

  def to_sek(amount: Any) -> Number:
    return sek_of_foreign(from_double(to_double(amount)), from_double(rate_value))

  try:
    async with ctx.session.begin_nested():
      updated = await select_one(
        ctx.session,
        """
          UPDATE invoices SET exchange_rate = :rate, exchange_rate_date = CAST(CAST(:rate_date AS text) AS date), subtotal_sek = :subtotal,
                              vat_amount_sek = :vat, total_sek = :total, updated_at = :now
          WHERE id = CAST(:id AS uuid) AND company_id = :c AND journal_entry_id IS NULL
          RETURNING *
        """,
        {
          "rate": from_double(rate_value),
          "rate_date": rate["date"],
          "subtotal": to_sek(invoice["subtotal"]),
          "vat": to_sek(invoice["vat_amount"]),
          "total": to_sek(invoice["total"]),
          "now": datetime.now(UTC),
          "id": invoice_id,
          "c": ctx.company_id,
        },
      )
  except DBAPIError as e:
    ctx.log.error("invoice fx refresh: persist failed", error=repr(e), invoiceId=invoice_id)
    return error_response(e, ctx.log, request_id=ctx.request_id)
  # TOCTOU: a concurrent send/book between the guard above and this write must lose.
  if updated is None:
    return error_response_from_code(
      "INVOICE_FX_REFRESH_BOOKED", ctx.log, request_id=ctx.request_id, details={"invoice_id": invoice_id, "reason": "booked_concurrently"}
    )

  # TOCTOU compensation: a booking flow that read the invoice at the OLD rate can commit its journal entry after the
  # journal_entries check and before invoices.journal_entry_id is stamped. Re-check by source_id; if an entry
  # appeared, restore the prior values via a CAS on the values this request just wrote and report the conflict.
  try:
    async with ctx.session.begin_nested():
      post_entries = await _entries_for_source(ctx, invoice_id)
  except DBAPIError as e:
    # Cannot tell whether a booking won the race: leave the update in place but make the blind spot visible.
    ctx.log.warning("invoice fx refresh: post-update booking recheck failed", invoiceId=invoice_id, error=pg_error_message(e))
    post_entries = []
  if post_entries:
    try:
      async with ctx.session.begin_nested():
        await ctx.session.execute(
          text("""
            UPDATE invoices SET exchange_rate = :rate, exchange_rate_date = CAST(CAST(:rate_date AS text) AS date), subtotal_sek = :subtotal,
                                vat_amount_sek = :vat, total_sek = :total, updated_at = :now
            WHERE id = CAST(:id AS uuid) AND company_id = :c AND exchange_rate = :written_rate
              AND exchange_rate_date = CAST(CAST(:written_date AS text) AS date)
          """),
          {
            "rate": None if stored_rate is None else from_double(to_double(stored_rate)),
            "rate_date": invoice["exchange_rate_date"],
            "subtotal": _numeric_or_none(invoice["subtotal_sek"]),
            "vat": _numeric_or_none(invoice["vat_amount_sek"]),
            "total": _numeric_or_none(invoice["total_sek"]),
            "now": datetime.now(UTC),
            "id": invoice_id,
            "c": ctx.company_id,
            "written_rate": from_double(rate_value),
            "written_date": rate["date"],
          },
        )
    except DBAPIError as e:
      ctx.log.error("invoice fx refresh: revert after concurrent booking failed", error=repr(e), invoiceId=invoice_id)
    return error_response_from_code(
      "INVOICE_FX_REFRESH_BOOKED",
      ctx.log,
      request_id=ctx.request_id,
      details={"invoice_id": invoice_id, "journal_entry_id": post_entries[0]["id"], "reason": "booked_concurrently_reverted"},
    )

  return _json({"data": updated})


@router.post("/invoices/{invoice_id}/convert", summary="Convert a proforma or an accepted quote to an invoice", response_model=None)
@with_route_context("invoice.convert", require_write=True)
async def convert_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Copies the data, generates an F-series number LAST, marks a proforma cancelled and a quote accepted; the new
  invoice links back through converted_from_id. Optional body (quotes only, crm#1196): {percent} or {amount} invoices
  that part of the quote's net; without a body the invoice bills everything not yet invoiced."""
  raw_body: Any = {}
  try:
    raw_text = (await request.body()).decode("utf-8", errors="replace")
    if js_trim(raw_text):
      raw_body = json.loads(raw_text)
  except ValueError:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"field": "body", "message": "Body is not valid JSON."})
  parsed = safe_parse(ConvertQuotePartSchema, raw_body if raw_body is not None else {})
  if not parsed.success:
    assert parsed.error is not None
    issues = [{"field": ".".join(str(p) for p in issue.path), "message": issue.message} for issue in parsed.error.issues]
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"issues": issues})
  body = zod_output(parsed.data)
  part = QuoteInvoicePart(percent=body.get("percent"), amount=body.get("amount")) if body else None

  result = await convert_to_invoice.convert_to_invoice(ctx.session, user_id=ctx.user.id, company_id=ctx.company_id, source_id=invoice_id, part=part)
  if not result.ok:
    if result.code == "INVOICE_CONVERT_FAILED":
      ctx.log.error("invoice conversion failed", error=repr(result.cause), sourceId=invoice_id)
      return JSONResponse({"error": get_error_message(result.cause)}, status_code=500)
    return error_response_from_code(
      result.code or "INTERNAL_ERROR",
      ctx.log,
      request_id=ctx.request_id,
      message_sv=result.message_sv,
      message_en=result.message_en,
      details=result.details if result.details is not None else UNDEFINED,
    )
  return _json({"data": result.invoice})


def _numeric_or_none(value: Any) -> Decimal | None:
  return None if value is None else from_double(to_double(value))


# ── GET /invoices/{id}/voucher-candidates ────────────────────────────────────────────────────────────────────────


_VOUCHER_CANDIDATE_COLUMNS = (
  "i.id, i.invoice_number, i.status, i.currency, i.total, i.paid_amount, i.remaining_amount, i.due_date, i.paid_at, i.exchange_rate, i.journal_entry_id,"
  + " i.customer_id,"
  + " (SELECT jsonb_build_object('id', cu.id, 'name', cu.name) FROM customers cu WHERE cu.id = i.customer_id) AS customer"
)


@router.get("/invoices/{invoice_id}/voucher-candidates", summary="Posted verifikat that could be this invoice's payment", response_model=None)
@with_route_context("invoice.voucher_candidates")
async def list_invoice_voucher_candidates(
  request: Request, ctx: RouteContext, invoice_id: str, voucher: Annotated[str | None, Query(description="A verifikat's number, such as A17")] = None
) -> Response:
  """Posted verifikat candidates that could be linked as payment for this invoice ("Befintlig verifikation" in
  PaymentBookingDialog). Only the fields the matcher reads are projected, so the customer row does not leak.

  A person picks here, so a verifikat that settles several invoices is offered too, with what it has left after the
  invoices already linked to it (crm#1434): such a candidate carries `link_amount`, the share the dialog proposes, and
  `already_linked` when other invoices use part of it. `?voucher=A17` returns only the verifikat named by that number, at
  any date: a konstaterad kundförlust or a late payment can be booked long after the window the suggestions search."""
  try:
    query = validate_query(request.query_params, VoucherCandidatesQuerySchema, log=ctx.log, operation="invoice.voucher_candidates")
  except ValidationFailed as failed:
    return failed.response
  voucher_text = zod_output(query).get("voucher")
  named = parse_voucher_number(voucher_text) if voucher_text else None
  try:
    async with ctx.session.begin_nested():
      invoice = await select_invoice_columns(
        ctx.session,
        invoice_id,
        ctx.company_id,
        _VOUCHER_CANDIDATE_COLUMNS,
      )
  except DBAPIError:
    invoice = None
  if invoice is None:
    return error_response_from_code("LINK_VOUCHER_INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  if invoice["status"] not in MATCHABLE_INVOICE_STATUSES:
    return _json({"data": {"candidates": [], "invoice_status": invoice["status"]}})
  # A search text that names no voucher number has nothing to look up.
  if voucher_text and named is None:
    return _json({"data": {"candidates": []}})
  candidates = await voucher_matching.find_matching_vouchers_for_invoice(ctx.session, ctx.company_id, invoice, include_shared=True, voucher=named)
  return _json({"data": {"candidates": candidates}})


# ── POST /invoices/{id}/link-to-voucher ──────────────────────────────────────────────────────────────────────────


@router.post("/invoices/{invoice_id}/link-to-voucher", summary="Mark an invoice paid by an existing verifikat", response_model=None)
@with_route_context("invoice.link_to_voucher", require_write=True)
async def link_invoice_to_voucher(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Marks an invoice as paid by linking an existing posted verifikat whose lines already credit AR (1510). Creates no
  new journal entry: only an invoice_payments row + invoice status advance. Vouchers that book income directly
  (1930 -> 3001) are refused with LINK_VOUCHER_NO_AR_CREDIT: those need gnubok_correct_entry first. A deferring
  company's unbooked invoice (defer_invoice_booking) gets its sale booked first by the Bokför step.

  `amount` states the share of the voucher that is this invoice's when the voucher settles several invoices; the rest of
  it stays available (`voucher_remaining`). Without it a voucher that has more left than the invoice needs is refused."""
  op_log = ctx.log.bind(invoiceId=invoice_id)
  try:
    body = zod_output(await validate_body(request, LinkInvoiceToVoucherSchema, log=op_log, operation="invoice.link_to_voucher"))
  except ValidationFailed as failed:
    return failed.response

  # Only a faktura carries a receivable to settle; a missing row falls through to the RPC's own 404.
  try:
    async with ctx.session.begin_nested():
      doc_row = await select_one(
        ctx.session,
        "SELECT document_type FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": invoice_id, "c": ctx.company_id},
      )
  except DBAPIError as e:
    op_log.error("link-to-voucher: document lookup failed", error=repr(e))
    return error_response(e, op_log, request_id=ctx.request_id)
  doc_type = (doc_row or {}).get("document_type")
  if doc_type and doc_type != "invoice":
    return error_response_from_code("MATCH_INVOICE_NOT_INVOICE_TYPE", op_log, request_id=ctx.request_id, details={"documentType": doc_type})

  outcome = await voucher_matching.link_invoice_to_voucher(
    ctx.session,
    ctx.user.id,
    ctx.company_id,
    invoice_id=invoice_id,
    journal_entry_id=body["journal_entry_id"],
    notes=body.get("notes"),
    amount=body.get("amount"),
  )
  if not outcome.ok:
    return error_response_from_code(
      outcome.code or "LINK_VOUCHER_DB_ERROR", op_log, request_id=ctx.request_id, details=UNDEFINED if outcome.details is None else outcome.details
    )
  result = outcome.result or {}
  return _json(
    {
      "data": {
        "invoice_status": result["invoiceStatus"],
        "paid_amount": result["paidAmount"],
        "remaining_amount": result["remainingAmount"],
        "payment_amount": result["paymentAmount"],
        "payment_id": result["paymentId"],
        "journal_entry_id": result["journalEntryId"],
        "voucher_remaining": result.get("voucherRemaining"),
        "reconciled_transaction_id": result["reconciledTransactionId"],
        # The sale verifikat this link booked first (defer_invoice_booking).
        **({"sale_journal_entry_id": result["saleJournalEntryId"]} if result.get("saleJournalEntryId") else {}),
      }
    }
  )


# ── POST /invoices/{id}/convert-to-order ─────────────────────────────────────────────────────────────────────────


@router.post("/invoices/{invoice_id}/convert-to-order", summary="Convert a proforma or quote to a draft sales order", response_model=None)
@with_route_context("invoice.convert_to_order", require_write=True)
async def convert_invoice_to_order(ctx: RouteContext, invoice_id: str) -> Response:
  """Proforma or offert -> draft kundorder. Sibling of /convert (-> invoice): copies the lines into a new order; the
  proforma is cancelled, the quote stays as accepted."""
  result = await convert_to_sales_order(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, invoice_id=invoice_id)
  if not result.ok:
    return service_failure_response(result, ctx.log, ctx.request_id)
  order = result.order or {}
  return _json({"data": order, "sales_order_id": order["id"]}, status_code=201)


# ── DELETE /invoices/{id} ────────────────────────────────────────────────────────────────────────────────────────


@router.delete("/invoices/{invoice_id}", summary="Delete or makulera a draft invoice", response_model=None)
@with_route_context("invoice.delete", require_write=True)
async def delete_invoice(ctx: RouteContext, invoice_id: str) -> Response:
  """An unnumbered draft is hard deleted (no F-series number consumed); a numbered draft is makulerad (status
  'cancelled', number retained, ML 17 kap 24§ / BFNAR 2013:2). Only drafts: sent or paid invoices are reversed with a
  credit note."""
  op_log = ctx.log.bind(invoiceId=invoice_id)
  result = await drafts.delete_draft_invoice(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, invoice_id=invoice_id)
  if not result.ok:
    return error_response_from_code(result.code or "INVOICE_DELETE_FAILED", op_log, request_id=ctx.request_id)
  if result.outcome == "deleted":
    return _json({"data": {"deleted": True}})
  return _json({"data": {"cancelled": True, "invoice_number": result.invoice_number}})


# ── POST /invoices/{id}/cancel ───────────────────────────────────────────────────────────────────────────────────


@router.post("/invoices/{invoice_id}/cancel", summary="Makulera a quote or a proforma invoice", response_model=None)
@with_route_context("invoice.cancel", require_write=True)
async def cancel_invoice(ctx: RouteContext, invoice_id: str) -> Response:
  """Makulerar a quote or a proforma invoice. A sales invoice is refused: a draft is deleted (DELETE /invoices/{id}) and
  an issued one credited. Cancelling an already cancelled document answers with it unchanged."""
  result = await cancel_quote_or_proforma(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, invoice_id=invoice_id)
  if result.ok:
    return _json({"data": result.invoice})
  if result.code == "DB_ERROR":
    ctx.log.error("invoice cancel failed", error=pg_error_message(result.cause) if result.cause else None, invoiceId=invoice_id)
    return error_response(result.cause, ctx.log, request_id=ctx.request_id)
  if result.code == "INVOICE_CANCEL_NOT_QUOTE_OR_PROFORMA":
    return error_response_from_code(result.code, ctx.log, request_id=ctx.request_id, details={"documentType": result.document_type})
  return error_response_from_code(result.code or "INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)


# ── PATCH /invoices/{id} ─────────────────────────────────────────────────────────────────────────────────────────


def _series_locked(document_type: str) -> bool:
  return document_type in ("quote", "delivery_note")


def _bind_invoice_value(key: str, value: Any) -> Any:
  if key in ("default_dimensions", "payment_details", "delivery_address"):
    return None if value is None and key != "default_dimensions" else json.dumps(value)
  if isinstance(value, float):
    return from_double(value)
  return value


_INVOICE_CASTS = {
  "customer_id": "uuid",
  "invoice_date": "date",
  "due_date": "date",
  "delivery_date": "date",
  "valid_until": "date",
  "exchange_rate_date": "date",
  "default_dimensions": "jsonb",
  "payment_details": "jsonb",
  "delivery_address": "jsonb",
  "payment_cash_account_id": "uuid",
}


@router.patch("/invoices/{invoice_id}", summary="Edit a draft invoice in place", response_model=None)
@with_route_context("invoice.update", require_write=True)
async def update_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Edit a DRAFT invoice (or proforma / delivery note / quote): header fields AND line items. The number and status
  are preserved, and invoice.created is never emitted. Validation and computation are shared with POST /invoices
  (build_invoice_write)."""
  try:
    input_ = zod_output(await validate_body(request, UpdateInvoiceSchema, log=ctx.log, operation="invoice.update"))
  except ValidationFailed as failed:
    return failed.response

  try:
    async with ctx.session.begin_nested():
      existing = await select_invoice_columns(
        ctx.session,
        invoice_id,
        ctx.company_id,
        "i.id, i.status, i.invoice_number, i.journal_entry_id, i.is_self_billed, i.credited_invoice_id, i.document_type, i.quote_status,"
        + " i.deduction_personnummer_encrypted, i.deduction_personnummer_last4, i.vat_treatment_override, i.delivery_country",
      )
  except DBAPIError:
    existing = None
  if existing is None:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  if not drafts.is_editable_invoice_draft(existing):
    return error_response_from_code("INVOICE_UPDATE_NOT_DRAFT", ctx.log, request_id=ctx.request_id)

  # An omitted document_type means "unchanged", never "invoice".
  existing_type = existing["document_type"] or "invoice"
  document_type = input_.get("document_type") or existing_type
  # Quotes, delivery notes and (since 20261012161600) proformas each number in their own series, so a numbered draft keeps
  # its type; an unnumbered faktura or proforma still switches freely.
  if existing_type != document_type and (_series_locked(existing_type) or _series_locked(document_type) or bool(existing["invoice_number"])):
    return error_response_from_code(
      "INVOICE_UPDATE_DOCUMENT_TYPE_LOCKED", ctx.log, request_id=ctx.request_id, details={"from": existing_type, "to": document_type}
    )

  try:
    async with ctx.session.begin_nested():
      customer = await select_one(
        ctx.session,
        "SELECT * FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": input_["customer_id"], "c": ctx.company_id},
      )
  except DBAPIError:
    customer = None
  if customer is None:
    return error_response_from_code("INVOICE_CUSTOMER_NOT_FOUND", ctx.log, request_id=ctx.request_id, details={"customerId": input_["customer_id"]})

  build = await build_invoice_write.build_invoice_write_data(
    ctx.session,
    company_id=ctx.company_id,
    customer=customer,
    document_type=document_type,
    input_=input_,
    # The stored personnummer exists only as ciphertext: an edit that leaves the field empty keeps it (#1175).
    existing_personnummer={"encrypted": existing["deduction_personnummer_encrypted"], "last4": existing["deduction_personnummer_last4"]}
    if existing["deduction_personnummer_encrypted"]
    else None,
    # The editor never sends vat_treatment / delivery_country, so a draft that stated its own treatment keeps it (#2906).
    existing_vat_override={"vat_treatment": existing["vat_treatment_override"], "delivery_country": existing["delivery_country"]},
  )
  if not build.ok:
    if build.db_error is not None:
      ctx.log.error("invoice write build failed on a DB lookup", error=repr(build.db_error))
      return error_response(build.db_error, ctx.log, request_id=ctx.request_id)
    return error_response_from_code(build.code or "INVOICE_CREATE_INSERT_FAILED", ctx.log, request_id=ctx.request_id, details=build.details)

  # Payee choice: omitted = unchanged; null = back to the per-currency default.
  payee_fields: dict[str, Any] = {}
  if "payment_cash_account_id" in input_:
    choice = await payee.resolve_invoice_payee_choice(ctx.session, ctx.company_id, input_["currency"], input_["payment_cash_account_id"])
    if not choice.ok:
      return error_response_from_code(choice.code or "INVOICE_PAYEE_ACCOUNT_INVALID", ctx.log, request_id=ctx.request_id, details=choice.details)
    payee_fields = choice.fields or {}

  # Öresavrundning is display-only and optional: an omitted flag must not reset the draft's stored one.
  update_fields = dict(build.invoice_fields)
  if "ore_rounding" not in input_:
    update_fields.pop("ore_rounding", None)
  sets = {**update_fields, **payee_fields, "updated_at": datetime.now(UTC)}
  assignments = ", ".join(f"{k} = CAST(CAST(:{k} AS text) AS {_INVOICE_CASTS[k]})" if k in _INVOICE_CASTS else f"{k} = :{k}" for k in sets)
  # The status guard turns a concurrent send/finalize into a 0-row update.
  try:
    async with ctx.session.begin_nested():
      updated = (
        await ctx.session.execute(
          text(f"UPDATE invoices SET {assignments} WHERE id = CAST(:_id AS uuid) AND company_id = CAST(:_c AS uuid) AND status = 'draft' RETURNING id"),
          {**{k: _bind_invoice_value(k, v) for k, v in sets.items()}, "_id": invoice_id, "_c": ctx.company_id},
        )
      ).all()
  except DBAPIError as e:
    ctx.log.error("invoice update failed", error=repr(e), invoiceId=invoice_id)
    return error_response_from_code(
      "INVOICE_CREATE_INSERT_FAILED", ctx.log, request_id=ctx.request_id, details={"pgCode": pg_error_code(e), "pgMessage": get_error_message(e)}
    )
  if not updated:
    return error_response_from_code("INVOICE_UPDATE_NOT_DRAFT", ctx.log, request_id=ctx.request_id)

  replaced = await drafts.replace_invoice_items(ctx.session, invoice_id, build.items)
  if not replaced.ok:
    if replaced.stage == "guard":
      return error_response_from_code(replaced.code or "INVOICE_UPDATE_DROPS_ORDER_LINK", ctx.log, request_id=ctx.request_id)
    ctx.log.error(f"invoice items {replaced.stage} failed on update", error=repr(replaced.error), invoiceId=invoice_id)
    assert replaced.error is not None
    return error_response_from_code(
      "INVOICE_CREATE_ITEMS_FAILED",
      ctx.log,
      request_id=ctx.request_id,
      details={"pgCode": pg_error_code(replaced.error), "pgMessage": get_error_message(replaced.error)},
    )

  try:
    async with ctx.session.begin_nested():
      complete = await select_invoice_with_customer_and_items(ctx.session, invoice_id)
  except DBAPIError:
    complete = None
  body: dict[str, Any] = {"data": complete}
  if build.warnings:
    body["warnings"] = build.warnings
  return _json(body)
