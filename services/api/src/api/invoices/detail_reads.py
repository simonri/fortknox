"""The browser reads of Accounted's invoice detail and edit pages (invoicing.web.01), which
ran through supabase-js on the company's rows. Fortknox-only routes (no routes.csv rows), each answering what the
PostgREST query handed back, scoped to the active company as the RLS policies scoped it:

  GET  /invoices/{id}                          `select('*, customer:customers(*), items:invoice_items(*)').single()`
  GET  /invoices/{id}/reminders                the sent reminders' history columns (never action_token), newest first
  GET  /invoices/{id}/payments                 invoice_payments with `journal_entries(voucher_series, voucher_number)`
  GET  /invoices/{id}/rot-rut-payout-items     rot_rut_payout_request_items with `request:rot_rut_payout_requests(...)`
  GET  /invoices/{id}/payment-vouchers         fetchInvoicePaymentVouchers (posted payment vouchers keyed on the invoice)
  GET  /invoices/{id}/booked-ore               readCreditNoteBookedOre, for the refund dialog (invoicing.web.10)
  GET  /invoices/{id}/related                  the deferred related-document reads, each null (or empty) on its own failure

A failed read answers 500 with the error; the page treats it as it treated `error`.

The invoicer role reads what its *_select_invoicer policies gave it (20261027130000_invoicer_company_role): the invoice,
its lines and customer, the related invoices and orders. Reminders, payments, ROT/RUT requests and verifikat had no such
policy, so those reads are empty for it. Its page never opens the refund dialog, so booked-ore stays closed.
"""

from typing import Any
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.auth.invoicer_role import is_invoicer_role
from api.bookkeeping.registered_from_books import is_registered_from_books
from api.bookkeeping.rows import pg_row
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context

# The routes register on the invoices router (api.py imports this module; the OpenAPI checks read endpoints.py).
from api.invoices.credit_note_booked_ore import read_credit_note_booked_ore
from api.invoices.endpoints import router
from api.invoices.payment_history_gap import fetch_invoice_payment_vouchers
from api.invoices.rows import select_invoice_columns, select_invoice_with_customer_and_items

# The reminder history card's columns. Never '*': action_token is the customer's bearer link, withheld from end-user
# roles by a column grant in Accounted. Sent reminders only: a reserved or failed row of the sender never reached the
# customer.
_REMINDER_HISTORY_SQL = """
  SELECT r.id, r.reminder_level, r.sent_at, r.email_to, r.response_type, r.response_note
  FROM invoice_reminders r
  WHERE r.invoice_id = CAST(:i AS uuid) AND r.company_id = CAST(:c AS uuid) AND r.sent_at IS NOT NULL
  ORDER BY r.sent_at DESC
"""

_PAYMENTS_SQL = """
  SELECT p.id, p.payment_date, p.amount, p.currency, p.journal_entry_id, p.source,
         (SELECT json_build_object('voucher_series', je.voucher_series, 'voucher_number', je.voucher_number)
          FROM journal_entries je WHERE je.id = p.journal_entry_id) AS journal_entries
  FROM invoice_payments p
  WHERE p.invoice_id = CAST(:i AS uuid) AND p.company_id = CAST(:c AS uuid)
  ORDER BY p.payment_date ASC
"""

# The view policy on the items is the request's company; an item whose request is outside it is not visible.
_PAYOUT_ITEMS_SQL = """
  SELECT it.id, it.requested_amount, it.decided_amount,
         json_build_object('status', rq.status, 'name', rq.name, 'created_at', rq.created_at,
                           'submitted_at', rq.submitted_at, 'decided_at', rq.decided_at) AS request
  FROM rot_rut_payout_request_items it
  JOIN rot_rut_payout_requests rq ON rq.id = it.request_id
  WHERE it.invoice_id = CAST(:i AS uuid) AND rq.company_id = CAST(:c AS uuid)
"""


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code, headers=PRIVATE_NO_STORE_HEADERS)


def _read_failed(e: DBAPIError) -> JSONResponse:
  return _json({"error": get_error_message(e)}, 500)


def _not_found(ctx: RouteContext) -> Response:
  return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


# ── GET /invoices/{id} ───────────────────────────────────────────────────────────────────────────────────────────


# `:uuid` keeps the single-segment routes of the same router (/invoices/recurring, /invoices/next-number) reachable
# whatever order the modules register in; an id that is not a uuid never reaches the handler.
@router.get("/invoices/{invoice_id:uuid}", summary="An invoice with its customer and lines", response_model=None)
@with_route_context("invoice.read")
async def get_invoice(ctx: RouteContext, invoice_id: UUID) -> Response:
  """`{data}`: the invoice row with `customer` (null when the customer was deleted) and `items` in display order. 404
  where `.single()` found no row."""
  try:
    async with ctx.session.begin_nested():
      row = await select_invoice_with_customer_and_items(ctx.session, str(invoice_id), ctx.company_id)
  except DBAPIError as e:
    return _read_failed(e)
  if row is None:
    return _not_found(ctx)
  return _json({"data": row})


# ── GET /invoices/{id}/reminders ─────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/reminders", summary="The reminder history of an invoice", response_model=None)
@with_route_context("invoice.reminders.list")
async def list_invoice_reminder_history(ctx: RouteContext, invoice_id: str) -> Response:
  """`{data: [{id, reminder_level, sent_at, email_to, response_type, response_note}]}`, newest first. Empty for an id that is not a
  uuid or an invoice outside the company."""
  if is_invoicer_role(ctx.role) or not is_uuid(invoice_id):
    return _json({"data": []})
  try:
    rows = await _rows(ctx.session, _REMINDER_HISTORY_SQL, {"i": invoice_id, "c": str(ctx.company_id)})
  except DBAPIError as e:
    return _read_failed(e)
  return _json({"data": rows})


# ── GET /invoices/{id}/payments ──────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/payments", summary="The payment rows of an invoice", response_model=None)
@with_route_context("invoice.payments.list")
async def list_invoice_payment_rows(ctx: RouteContext, invoice_id: str) -> Response:
  """`{data: [{id, payment_date, amount, currency, journal_entry_id, source, journal_entries: {voucher_series,
  voucher_number} | null}]}`, oldest first."""
  if is_invoicer_role(ctx.role) or not is_uuid(invoice_id):
    return _json({"data": []})
  try:
    rows = await _rows(ctx.session, _PAYMENTS_SQL, {"i": invoice_id, "c": str(ctx.company_id)})
  except DBAPIError as e:
    return _read_failed(e)
  return _json({"data": rows})


# ── GET /invoices/{id}/rot-rut-payout-items ──────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/rot-rut-payout-items", summary="The ROT/RUT begäran rows an invoice is part of", response_model=None)
@with_route_context("invoice.rot_rut_payout_items.list")
async def list_invoice_payout_items(ctx: RouteContext, invoice_id: str) -> Response:
  """`{data: [{id, requested_amount, decided_amount, request: {status, name, created_at, submitted_at,
  decided_at}}]}` (usually 0 or 1 rows)."""
  if is_invoicer_role(ctx.role) or not is_uuid(invoice_id):
    return _json({"data": []})
  try:
    rows = await _rows(ctx.session, _PAYOUT_ITEMS_SQL, {"i": invoice_id, "c": str(ctx.company_id)})
  except DBAPIError as e:
    return _read_failed(e)
  return _json({"data": rows})


# ── GET /invoices/{id}/payment-vouchers ──────────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/payment-vouchers", summary="Posted payment vouchers keyed on an invoice", response_model=None)
@with_route_context("invoice.payment_vouchers.list")
async def list_invoice_payment_vouchers(ctx: RouteContext, invoice_id: str) -> Response:
  """`{data: [{id, entry_date, voucher_series, voucher_number}]}`, oldest first; 500 when the lookup failed (the
  page's null: unknown must never read as "no voucher")."""
  if is_invoicer_role(ctx.role) or not is_uuid(invoice_id):
    return _json({"data": []})
  vouchers = await fetch_invoice_payment_vouchers(ctx.session, invoice_id, company_id=ctx.company_id)
  if vouchers is None:
    return _json({"error": "payment voucher lookup failed"}, 500)
  return _json({"data": vouchers})


# ── GET /invoices/{id}/booked-ore ────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/booked-ore", summary="The öresavrundning a credit note's verifikat booked", response_model=None)
@with_route_context("invoice.booked_ore.read")
async def get_credit_note_booked_ore(ctx: RouteContext, invoice_id: str) -> Response:
  """`{data: {booked_ore}}` in kronor, 0 when the verifikat booked none; 404 for an invoice outside the company; 500 when
  the read failed (the dialog then books nothing: guessing 0 would quote the wrong figure)."""
  try:
    async with ctx.session.begin_nested():
      note = await select_invoice_columns(ctx.session, invoice_id, ctx.company_id, "total, currency, journal_entry_id")
      if note is None:
        return _not_found(ctx)
      booked_ore = await read_credit_note_booked_ore(ctx.session, ctx.company_id, note)
  except DBAPIError as e:
    return _read_failed(e)
  return _json({"data": {"booked_ore": booked_ore}})


# ── GET /invoices/{id}/related ───────────────────────────────────────────────────────────────────────────────────

_RELATED_INVOICE_COLUMNS = """
  i.id, i.status, i.credited_invoice_id, i.converted_from_id, i.document_type, i.journal_entry_id,
  ARRAY(SELECT it.id FROM invoice_items it WHERE it.invoice_id = i.id) AS item_ids
"""
_CREDIT_NOTES_SQL = """
  SELECT id, invoice_number, status, credit_undone_at FROM invoices
  WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:i AS uuid)
    AND (status <> 'cancelled' OR credit_undone_at IS NOT NULL)
"""
_ORIGINAL_SQL = """
  SELECT id, invoice_number, status, journal_entry_id, paid_at, paid_amount, total FROM invoices
  WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)
"""
_CONVERTED_FROM_SQL = """
  SELECT id, invoice_number, document_type FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)
"""
_QUOTE_INVOICES_SQL = """
  SELECT id, invoice_number, status, subtotal FROM invoices
  WHERE company_id = CAST(:c AS uuid) AND converted_from_id = CAST(:i AS uuid) AND status <> 'cancelled'
  ORDER BY created_at DESC
"""
_QUOTE_ORDER_SQL = """
  SELECT id, order_number FROM sales_orders
  WHERE company_id = CAST(:c AS uuid) AND source_invoice_id = CAST(:i AS uuid) AND status <> 'cancelled'
  ORDER BY created_at DESC LIMIT 1
"""
_REGISTRATION_VOUCHER_SQL = """
  SELECT voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)
"""


async def _list(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """The rows, or none when the read failed, as the page read only `data`."""
  try:
    return await _rows(session, sql, params)
  except DBAPIError:
    return []


async def _single(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """The one row, or None. `.maybeSingle()` answered an error (data null) for more than one row and `.single()` also
  for none; a failed read is null too, as the page read only `data`."""
  try:
    rows = await _rows(session, sql, params)
  except DBAPIError:
    return None
  return rows[0] if len(rows) == 1 else None


@router.get("/invoices/{invoice_id}/related", summary="The documents an invoice is related to", response_model=None)
@with_route_context("invoice.related.read")
async def get_invoice_related_documents(ctx: RouteContext, invoice_id: str) -> Response:
  """`{data: {credit_note, undone_credit_note, original_invoice, converted_from, quote_invoices, quote_order,
  registration_voucher}}`, each read only under the page's condition on the invoice row and null (quote_invoices empty)
  when it does not apply, found nothing or failed:

  - credit_note: the live credit note of an issued invoice that is not itself a credit note.
  - undone_credit_note: its credit note whose credit was undone (Ångra kreditering), kept with its number.
  - original_invoice: the invoice a credit note credits.
  - converted_from: the proforma or quote this invoice was converted from.
  - quote_invoices: every live invoice created from a quote (it can be invoiced in parts), newest first.
  - quote_order: the newest live sales order created from a quote.
  - registration_voucher: the verifikat behind an invoice registered from the books (crm#1131)."""
  try:
    async with ctx.session.begin_nested():
      invoice = await select_invoice_columns(
        ctx.session,
        invoice_id,
        ctx.company_id,
        _RELATED_INVOICE_COLUMNS,
      )
  except DBAPIError as e:
    return _read_failed(e)
  if invoice is None:
    return _not_found(ctx)

  c = str(ctx.company_id)
  is_quote = invoice["document_type"] == "quote"
  # partially_paid: what an undone credit can restore (the undone credit note is linked).
  credit_notes = (
    await _list(ctx.session, _CREDIT_NOTES_SQL, {"c": c, "i": invoice_id})
    if not invoice["credited_invoice_id"] and invoice["status"] in ("sent", "paid", "partially_paid", "overdue", "credited")
    else []
  )
  credit_note = next((n for n in credit_notes if n["status"] != "cancelled"), None)
  undone_credit_note = next((n for n in credit_notes if n["credit_undone_at"]), None)
  original = await _single(ctx.session, _ORIGINAL_SQL, {"c": c, "i": invoice["credited_invoice_id"]}) if invoice["credited_invoice_id"] else None
  converted = await _single(ctx.session, _CONVERTED_FROM_SQL, {"c": c, "i": invoice["converted_from_id"]}) if invoice["converted_from_id"] else None
  quote_invoices = await _list(ctx.session, _QUOTE_INVOICES_SQL, {"c": c, "i": invoice_id}) if is_quote else []
  quote_order = await _single(ctx.session, _QUOTE_ORDER_SQL, {"c": c, "i": invoice_id}) if is_quote else None
  registration_voucher = (
    await _single(ctx.session, _REGISTRATION_VOUCHER_SQL, {"c": c, "i": invoice["journal_entry_id"]})
    if not is_invoicer_role(ctx.role) and is_registered_from_books(invoice, invoice["item_ids"])
    else None
  )
  return _json(
    {
      "data": {
        "credit_note": credit_note,
        "undone_credit_note": undone_credit_note,
        "original_invoice": original,
        "converted_from": converted,
        "quote_invoices": quote_invoices,
        "quote_order": quote_order,
        "registration_voucher": registration_voucher,
      }
    }
  )
