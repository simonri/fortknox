"""The browser reads of Accounted's enable-banking settings panel and account picker (banking.web.07), which ran through
supabase-js. Each route answers what the PostgREST query handed back, scoped as the RLS policy scoped it:
bank_connections_select is `company_id IN (SELECT user_company_ids())`, so the panel's cross-company reads see every
company the caller is a current member of (archived companies excluded), and the active-company reads add the
`company_id = <active>` filter the component sent.

BankingSettingsPanel (its two lists are Enable Banking's; an Open Payments connection is listed by its own section):
- GET /bank-connections: `bank_connections.select('*').eq('company_id', company.id).order('created_at', desc)`.
  Of every aggregator, since the Kopplingar list reads it too; the panel keeps the Enable Banking rows (its
  `.eq('aggregator', 'enable_banking')`).
- GET /bank-connections/user-companies: `select('bank_name, company_id, session_id, status').in('status',
  ['active', 'pending_selection']).eq('aggregator', 'enable_banking')` over every company of the caller (the one-session-per-PSU warning).
- GET /bank-connections/{id}/company: `select('company_id').eq('id', id).maybeSingle()`, the OAuth callback's owner
  lookup; `{company_id: null}` when the caller cannot see the row (or the id is no uuid).

AccountPickerDialog:
- GET /bank-connections/booked-coverage: the newest posted journal_entries.entry_date and the earliest
  fiscal_year_start of an SIE import that is in place (whereSieImportInPlace); each read failing alone answers null for it, as the dialog read `data` and ignored
  `error`.
- GET /bank-connections/{id}/latest-import: the newest transaction date of the connection and of the rows it
  superseded. A failed superseded lookup falls back to the connection alone; a failed transaction read answers 500,
  because the dialog must not take an unknown state for a first connect.
"""

from __future__ import annotations

from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping.rows import pg_row, pg_value
from api.common.error_messages import get_error_message
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.open_banking.endpoints import router
from api.transactions.migration_coverage import SIE_IMPORT_IN_PLACE_SQL

# bank_connections_select's predicate, user_company_ids() for the request's user.
_CALLER_COMPANIES = """
  (SELECT cm.company_id FROM company_members cm JOIN companies co ON co.id = cm.company_id
   WHERE cm.user_id = :u AND co.archived_at IS NULL)
"""


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


async def _rows(ctx: RouteContext, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with ctx.session.begin_nested():
    rows = (await ctx.session.execute(text(sql), params)).mappings().all()
  return [pg_row(r) for r in rows]


async def _scalar(ctx: RouteContext, sql: str, params: dict[str, Any]) -> Any:
  async with ctx.session.begin_nested():
    value = (await ctx.session.execute(text(sql), params)).scalar_one_or_none()
  return pg_value(value)


@router.get("/bank-connections", summary="The company's bank connections for the banking settings panel", response_model=None)
@with_route_context("bank_connection.list")
async def list_bank_connections(ctx: RouteContext) -> Response:
  """`{data: [...]}`: every column of the company's bank connections, newest first."""
  try:
    data = await _rows(ctx, "SELECT * FROM bank_connections WHERE company_id = :c ORDER BY created_at DESC", {"c": ctx.company_id})
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": data})


@router.get("/bank-connections/user-companies", summary="Live bank connections in every company of the caller", response_model=None)
@with_route_context("bank_connection.user_companies")
async def list_user_company_bank_connections(ctx: RouteContext) -> Response:
  """`{data: [{bank_name, company_id, session_id, status}]}` for the active and pending_selection connections of every
  company the caller is a member of (the panel drops the active company's own rows itself)."""
  try:
    data = await _rows(
      ctx,
      f"""SELECT bank_name, company_id, session_id, status FROM bank_connections
          WHERE aggregator = 'enable_banking' AND status IN ('active', 'pending_selection') AND company_id IN {_CALLER_COMPANIES}""",
      {"u": ctx.user.id},
    )
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": data})


@router.get("/bank-connections/booked-coverage", summary="What the books already cover, for the account picker's lookback", response_model=None)
@with_route_context("bank_connection.booked_coverage")
async def booked_coverage(ctx: RouteContext) -> Response:
  """`{last_booked_date, sie_coverage_start}` (YYYY-MM-DD or null)."""
  try:
    last_booked = await _scalar(
      ctx,
      "SELECT entry_date FROM journal_entries WHERE company_id = :c AND status = 'posted' ORDER BY entry_date DESC LIMIT 1",
      {"c": ctx.company_id},
    )
  except DBAPIError:
    last_booked = None
  try:
    sie_start = await _scalar(
      ctx,
      f"""SELECT fiscal_year_start FROM sie_imports
         WHERE company_id = :c AND {SIE_IMPORT_IN_PLACE_SQL} AND fiscal_year_start IS NOT NULL
         ORDER BY fiscal_year_start ASC LIMIT 1""",
      {"c": ctx.company_id},
    )
  except DBAPIError:
    sie_start = None
  return _json({"last_booked_date": last_booked, "sie_coverage_start": sie_start})


@router.get("/bank-connections/{connection_id}/company", summary="The company a bank connection belongs to", response_model=None)
@with_route_context("bank_connection.company")
async def bank_connection_company(ctx: RouteContext, connection_id: str) -> Response:
  """`{company_id}`, or null when the connection is not in one of the caller's companies."""
  if not is_uuid(connection_id):
    return _json({"company_id": None})
  try:
    owner = await _scalar(
      ctx,
      f"SELECT company_id FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id IN {_CALLER_COMPANIES}",
      {"id": connection_id, "u": ctx.user.id},
    )
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"company_id": owner})


@router.get("/bank-connections/{connection_id}/latest-import", summary="The newest transaction a bank connection imported", response_model=None)
@with_route_context("bank_connection.latest_import")
async def bank_connection_latest_import(ctx: RouteContext, connection_id: str) -> Response:
  """`{date}`: the newest transaction date of the connection or a connection it superseded, null on a first
  connect."""
  if not is_uuid(connection_id):
    return _json({"error": f'invalid input syntax for type uuid: "{connection_id}"'}, 500)
  probe_ids = [connection_id]
  try:
    superseded = await _rows(
      ctx,
      "SELECT id FROM bank_connections WHERE company_id = :c AND superseded_by = CAST(:id AS uuid)",
      {"c": ctx.company_id, "id": connection_id},
    )
    probe_ids += [r["id"] for r in superseded]
  except DBAPIError:
    pass
  try:
    latest = await _scalar(
      ctx,
      """SELECT date FROM transactions
         WHERE company_id = :c AND bank_connection_id = ANY(CAST(:ids AS uuid[]))
         ORDER BY date DESC LIMIT 1""",
      {"c": ctx.company_id, "ids": probe_ids},
    )
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"date": latest})
