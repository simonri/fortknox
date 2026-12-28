"""The browser reads of Accounted's invoice and quote list page (src/app/(dashboard)/invoices/page.tsx, invoicing.web.02,
at the pin by invoicing.delta.02), which ran through supabase-js on the company's rows. Fortknox-only routes (no
routes.csv rows), each answering what the page's query handed back, scoped to the active company as the RLS policies
scoped it:

  GET /invoices/list-rows          the columns the list reads (lib/invoices/invoice-list-row.ts InvoiceListRow) with
                                   customer:customers(name), ordered `invoice_date desc, id desc`. `kind=quote` reads
                                   quotes only, `from`/`to` one fiscal year's invoice dates, `limit`/`offset` one page
                                   (`.range(from, to)`; without a limit every row)
  GET /invoices/deduction-facts    fetchDeductionFacts' two reads: every begäran with the invoices in it, and the kinds
                                   of the deduction lines of the invoices whose deduction_total is above zero
  GET /invoices/register-facts     what one fiscal year's rows cannot answer: any row at all (`kind=quote`: any quote),
                                   and any issued invoice past due that is not a credit note
  GET /invoices/collection-cases   the collection_open_invoice_ids and collection_attention_case_ids RPCs
  GET /invoices/register-coverage  fetchInvoiceRegisterCoverage (lib/reports/invoice-register-coverage.ts)

A failed row or deduction read answers 500 with the error (fetchAllRows threw, and the page says the list failed). The
facts and the cases answer null for a read that failed, so one failure leaves the others standing, as the page's
Promise.allSettled did. The coverage read never fails: a failed lookup is NO_INVOICE_REGISTER_COVERAGE, as the helper
returned.

The invoicer role reads what its *_select_invoicer policies gave it (20261027130000_invoicer_company_role): invoices,
their lines and customers. The begäran, the collection cases and the verifikat have no such policy, so for that role
they read as empty.
"""

import datetime as dt
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from api.agent.worklist_collections import collection_attention_case_ids
from api.auth.invoicer_role import is_invoicer_role
from api.bookkeeping.credit_note_state import EXCLUDE_CREDIT_NOTES_SQL
from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.invariants.iso_date import is_sane_date_string
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.invoices.collection_reads import collection_open_invoice_ids

# The routes register on the invoices router (api.py imports this module; the OpenAPI checks read endpoints.py).
from api.invoices.endpoints import router
from api.reports.invoice_register_coverage import NO_INVOICE_REGISTER_COVERAGE, fetch_invoice_register_coverage

_LIST_ROWS_SQL = """
  SELECT i.id, i.customer_id, i.invoice_number, i.external_invoice_number, i.is_self_billed, i.document_type, i.status,
    i.quote_status, i.invoice_date, i.due_date, i.valid_until, i.subtotal, i.total, i.total_sek, i.currency, i.ore_rounding,
    i.credited_invoice_id, i.credit_undone_at, i.remaining_amount, i.paid_at, i.deduction_total, i.journal_entry_id,
    (SELECT json_build_object('name', cu.name) FROM customers cu WHERE cu.id = i.customer_id) AS customer
  FROM invoices i
  WHERE i.company_id = CAST(:c AS uuid)
    AND (NOT CAST(:quotes AS boolean) OR i.document_type = 'quote')
    AND (CAST(:from_ AS date) IS NULL OR i.invoice_date >= CAST(:from_ AS date))
    AND (CAST(:to AS date) IS NULL OR i.invoice_date <= CAST(:to AS date))
  ORDER BY i.invoice_date DESC, i.id DESC
  LIMIT CAST(:limit AS integer) OFFSET CAST(:offset AS integer)
"""

# Every begäran, whatever its invoices' deduction is today: a reverted deduction keeps its begäran history.
_DEDUCTION_REQUESTS_SQL = """
  SELECT rq.id, rq.status, rq.created_at,
    COALESCE((
      SELECT json_agg(json_build_object('invoice_id', it.invoice_id) ORDER BY it.id)
      FROM rot_rut_payout_request_items it
      WHERE it.request_id = rq.id
    ), '[]'::json) AS items
  FROM rot_rut_payout_requests rq
  WHERE rq.company_id = CAST(:c AS uuid)
  ORDER BY rq.created_at, rq.id
"""

# The embed filter narrows the embedded lines only (no !inner): an invoice without deduction lines is still listed,
# with `deduction_lines: []`. Ordered as the partial index on (company_id, deduction_total) is.
_DEDUCTION_INVOICES_SQL = """
  SELECT i.id,
    COALESCE((
      SELECT json_agg(json_build_object('deduction_type', ii.deduction_type) ORDER BY ii.sort_order, ii.id)
      FROM invoice_items ii
      WHERE ii.invoice_id = i.id AND ii.deduction_type IS NOT NULL
    ), '[]'::json) AS deduction_lines
  FROM invoices i
  WHERE i.company_id = CAST(:c AS uuid) AND i.deduction_total > 0
  ORDER BY i.deduction_total, i.id
"""

_ANY_ROW_SQL = """
  SELECT EXISTS (
    SELECT 1 FROM invoices
    WHERE company_id = CAST(:c AS uuid) AND (NOT CAST(:quotes AS boolean) OR document_type = 'quote')
  )
"""

# isPastDue on an issued invoice that is not a credit note.
_ANY_PAST_DUE_SQL = f"""
  SELECT EXISTS (
    SELECT 1 FROM invoices
    WHERE company_id = CAST(:c AS uuid)
      AND document_type = 'invoice'
      AND status NOT IN ('draft', 'cancelled')
      AND due_date < CAST(:today AS date)
      AND {EXCLUDE_CREDIT_NOTES_SQL}
  )
"""


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code, headers=PRIVATE_NO_STORE_HEADERS)


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def _list_rows(session: AsyncSession, company_id: UUID, params: dict[str, Any]) -> list[dict[str, Any]]:
  return await _rows(session, _LIST_ROWS_SQL, {"c": str(company_id), **params})


async def _settled[T](session: AsyncSession, read: Callable[[], Awaitable[T]]) -> T | None:
  """The read's answer, or None when it failed (or its owner is not ported yet)."""
  try:
    async with session.begin_nested():
      return await read()
  except (DBAPIError, PortStub):
    return None


def _page_param(raw: str | None) -> int | None:
  return int(raw) if raw is not None and raw.isascii() and raw.isdigit() and len(raw) < 10 else None


@router.get("/invoices/list-rows", summary="The company's invoices for the invoice and quote lists", response_model=None)
@with_route_context("invoice.list_rows")
async def list_invoice_list_rows(request: Request, ctx: RouteContext) -> Response:
  """`{data: [InvoiceListRow without its deduction facts]}`, newest first (invoice_date, then id, descending). Query:
  `kind=quote`, `from` and `to` (YYYY-MM-DD, inclusive), `limit` and `offset`."""
  query = request.query_params
  dates = {"from_": query.get("from"), "to": query.get("to")}
  pages = {"limit": query.get("limit"), "offset": query.get("offset")}
  if any(v is not None and not is_sane_date_string(v) for v in dates.values()):
    return _json({"error": "from and to must be YYYY-MM-DD"}, 400)
  if any(v is not None and _page_param(v) is None for v in pages.values()):
    return _json({"error": "limit and offset must be non-negative integers"}, 400)
  params = {
    "quotes": query.get("kind") == "quote",
    **{k: dt.date.fromisoformat(v) if v else None for k, v in dates.items()},
    "limit": _page_param(pages["limit"]),
    "offset": _page_param(pages["offset"]) or 0,
  }
  try:
    rows = await _list_rows(ctx.session, ctx.company_id, params)
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": rows})


@router.get("/invoices/deduction-facts", summary="The company's ROT/RUT requests and deduction lines, by invoice", response_model=None)
@with_route_context("invoice.deduction_facts")
async def get_invoice_deduction_facts(ctx: RouteContext) -> Response:
  """`{data: {requests: [{id, status, created_at, items: [{invoice_id}]}], invoices: [{id, deduction_lines:
  [{deduction_type}]}]}}`: what the list's skattereduktion column reads beyond the row."""
  params = {"c": str(ctx.company_id)}
  try:
    requests = [] if is_invoicer_role(ctx.role) else await _rows(ctx.session, _DEDUCTION_REQUESTS_SQL, params)
    invoices = await _rows(ctx.session, _DEDUCTION_INVOICES_SQL, params)
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": {"requests": requests, "invoices": invoices}})


@router.get("/invoices/register-facts", summary="Whether the company has any invoice, and any past due", response_model=None)
@with_route_context("invoice.register_facts")
async def get_invoice_register_facts(request: Request, ctx: RouteContext) -> Response:
  """`{data: {any_row, any_past_due}}`, each a boolean or null when its read failed. With `kind=quote`, any_row asks for
  quotes only."""
  session = ctx.session
  params = {"c": str(ctx.company_id)}
  quotes = request.query_params.get("kind") == "quote"
  today = dt.date.fromisoformat(today_iso_stockholm())

  async def any_row() -> bool:
    return (await session.execute(text(_ANY_ROW_SQL), {**params, "quotes": quotes})).scalar_one()

  async def any_past_due() -> bool:
    return (await session.execute(text(_ANY_PAST_DUE_SQL), {**params, "today": today})).scalar_one()

  return _json({"data": {"any_row": await _settled(session, any_row), "any_past_due": await _settled(session, any_past_due)}})


@router.get("/invoices/collection-cases", summary="The company's open collection cases and those needing a person", response_model=None)
@with_route_context("invoice.collection_cases")
async def get_invoice_collection_cases(ctx: RouteContext) -> Response:
  """`{data: {open: [{invoice_id, case_id, stage, decision_kind, in_collection, display_name}], attention: [{case_id,
  invoice_id, reason}]}}`, each null when its read failed."""
  if is_invoicer_role(ctx.role):
    return _json({"data": {"open": [], "attention": []}})
  session, company_id = ctx.session, ctx.company_id
  open_cases = await _settled(session, lambda: collection_open_invoice_ids(session, company_id))
  attention = await _settled(session, lambda: collection_attention_case_ids(session, company_id))
  return _json({"data": {"open": open_cases, "attention": attention}})


@router.get("/invoices/register-coverage", summary="Where the invoice register starts covering the bookkeeping", response_model=None)
@with_route_context("invoice.register_coverage")
async def get_invoice_register_coverage(ctx: RouteContext) -> Response:
  """`{data: {covers_from, has_pre_register_invoices}}`; NO_INVOICE_REGISTER_COVERAGE when the lookup failed."""
  try:
    coverage = await fetch_invoice_register_coverage(ctx.session, ctx.company_id)
  except DBAPIError:
    coverage = NO_INVOICE_REGISTER_COVERAGE
  if is_invoicer_role(ctx.role):
    coverage = {**coverage, "has_pre_register_invoices": False}
  return _json({"data": coverage})
