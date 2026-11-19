"""The browser reads of Accounted's transactions page and its components (banking.web.02 and the web.03-06 files it
ports early), which ran through supabase-js on the company's rows. Each route answers what the PostgREST query
handed back, scoped to the active company as the RLS policy scoped it.

- GET /transactions/bank-sync-count: BankSyncSinceLastVisit's head count of Enable Banking rows created after the
  stored visit marker (`.select('id', { count: 'exact', head: true }).eq('import_source', 'enable_banking')
  .gt('created_at', since)`).
- GET /bank-connections/status: BankSyncStatusChip's `bank_connections.select('id, status, last_synced_at,
  consent_expires')`.

A failed read answers 500 with the error, and both components treat any failure the way they treated `error`.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping.rows import pg_row
from api.common.error_messages import get_error_message
from api.common.route_context import RouteContext, with_route_context
from api.transactions.endpoints import router as transactions_router

router = transactions_router  # registers on the module's one router

_COUNT_SQL = """
  SELECT count(*) FROM transactions
  WHERE company_id = :c AND import_source = 'enable_banking' AND created_at > CAST(CAST(:since AS text) AS timestamptz)
"""


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


@router.get("/transactions/bank-sync-count", summary="Enable Banking rows created since a moment", response_model=None)
@with_route_context("transaction.bank_sync_count")
async def bank_sync_count(request: Request, ctx: RouteContext) -> Response:
  """`{count}`: the company's transactions with import_source 'enable_banking' and created_at after `since` (an
  ISO timestamp, compared as PostgREST compared the filter value, cast to timestamptz)."""
  since = request.query_params.get("since")
  if not since:
    return _json({"error": "since krävs"}, 400)
  try:
    async with ctx.session.begin_nested():
      count = (
        await ctx.session.execute(
          text(_COUNT_SQL),
          {"c": ctx.company_id, "since": since},
        )
      ).scalar_one()
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"count": int(count)})


@router.get("/bank-connections/status", summary="The company's bank connections for the sync chip", response_model=None)
@with_route_context("bank_connection.status")
async def bank_connection_status(ctx: RouteContext) -> Response:
  """`{data: [{id, status, last_synced_at, consent_expires}]}` for every bank connection of the company, in the
  table's order (the select had no order)."""
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text("SELECT id, status, last_synced_at, consent_expires FROM bank_connections WHERE company_id = :c"),
            {"c": ctx.company_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": [pg_row(r) for r in rows]})
