"""The browser reads of Accounted's invoice and quote list page (src/app/(dashboard)/invoices/page.tsx, invoicing.web.02),
which ran through supabase-js on the company's rows. Fortknox-only routes (no routes.csv rows), each answering what the
page's query handed back, scoped to the active company as the RLS policies scoped it:

  GET /invoices/list-rows          fetchAllRows over `invoices.select('*, customer:customers(name),
                                   rot_rut_items:rot_rut_payout_request_items(request:rot_rut_payout_requests(id, status,
                                   created_at)), deduction_lines:invoice_items(deduction_type)')`, the deduction-line embed
                                   narrowed by `.not('deduction_lines.deduction_type', 'is', null)`, ordered
                                   `invoice_date desc, id desc`: every row, since the page paged past PostgREST's cap
  GET /invoices/register-coverage  fetchInvoiceRegisterCoverage (lib/invoices/invoice-register-coverage.ts)
  GET /invoices/calendar-rows      CalendarWorkspace's `invoices.select('*, customer:customers(name)').order('due_date')`

A failed list read answers 500 with the error (fetchAllRows threw, and the page toasted). The coverage read never
fails: a failed lookup is NO_INVOICE_REGISTER_COVERAGE, as the helper returned.
"""

from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.bookkeeping.rows import pg_row
from api.common.error_messages import get_error_message
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.route_context import RouteContext, with_route_context

# The routes register on the invoices router (api.py imports this module; the OpenAPI checks read endpoints.py).
from api.invoices.endpoints import router
from api.invoices.register_coverage import NO_INVOICE_REGISTER_COVERAGE, fetch_invoice_register_coverage

# The embed filter narrows the embedded lines only (no !inner): an invoice without deduction lines is still listed,
# with `deduction_lines: []`. The begäran items are visible through the request's company (the items' view policy).
_LIST_ROWS_SQL = """
  SELECT i.*,
    (SELECT json_build_object('name', cu.name) FROM customers cu WHERE cu.id = i.customer_id) AS customer,
    COALESCE((
      SELECT json_agg(
        json_build_object('request', json_build_object('id', rq.id, 'status', rq.status, 'created_at', rq.created_at))
        ORDER BY rq.created_at, it.id)
      FROM rot_rut_payout_request_items it
      JOIN rot_rut_payout_requests rq ON rq.id = it.request_id
      WHERE it.invoice_id = i.id AND rq.company_id = CAST(:c AS uuid)
    ), '[]'::json) AS rot_rut_items,
    COALESCE((
      SELECT json_agg(json_build_object('deduction_type', ii.deduction_type) ORDER BY ii.sort_order, ii.id)
      FROM invoice_items ii
      WHERE ii.invoice_id = i.id AND ii.deduction_type IS NOT NULL
    ), '[]'::json) AS deduction_lines
  FROM invoices i
  WHERE i.company_id = CAST(:c AS uuid)
  ORDER BY i.invoice_date DESC, i.id DESC
"""


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code, headers=PRIVATE_NO_STORE_HEADERS)


async def _list_rows(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  async with session.begin_nested():
    return [pg_row(r) for r in (await session.execute(text(_LIST_ROWS_SQL), {"c": str(company_id)})).mappings().all()]


@router.get("/invoices/list-rows", summary="Every invoice of the company for the invoice and quote lists", response_model=None)
@with_route_context("invoice.list_rows")
async def list_invoice_list_rows(ctx: RouteContext) -> Response:
  """`{data: [invoice + {customer: {name} | null, rot_rut_items: [{request: {id, status, created_at}}],
  deduction_lines: [{deduction_type}]}]}`, newest first (invoice_date, then id, descending)."""
  try:
    rows = await _list_rows(ctx.session, ctx.company_id)
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": rows})


_CALENDAR_ROWS_SQL = """
  SELECT i.*, (SELECT json_build_object('name', cu.name) FROM customers cu WHERE cu.id = i.customer_id) AS customer
  FROM invoices i
  WHERE i.company_id = CAST(:c AS uuid)
  ORDER BY i.due_date
"""


@router.get("/invoices/calendar-rows", summary="Every invoice of the company for the payment calendar", response_model=None)
@with_route_context("invoice.calendar_rows")
async def list_invoice_calendar_rows(ctx: RouteContext) -> Response:
  """CalendarWorkspace's `invoices.select('*, customer:customers(name)').order('due_date')` (invoicing gate):
  `{data: [invoice + {customer: {name} | null}]}`, by due date ascending, unpaged."""
  try:
    async with ctx.session.begin_nested():
      rows = [pg_row(r) for r in (await ctx.session.execute(text(_CALENDAR_ROWS_SQL), {"c": str(ctx.company_id)})).mappings().all()]
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": rows})


@router.get("/invoices/register-coverage", summary="Where the invoice register starts covering the bookkeeping", response_model=None)
@with_route_context("invoice.register_coverage")
async def get_invoice_register_coverage(ctx: RouteContext) -> Response:
  """`{data: {covers_from, has_pre_register_invoices}}`; NO_INVOICE_REGISTER_COVERAGE when the lookup failed."""
  try:
    coverage = await fetch_invoice_register_coverage(ctx.session, ctx.company_id)
  except DBAPIError:
    coverage = NO_INVOICE_REGISTER_COVERAGE
  return _json({"data": coverage})
