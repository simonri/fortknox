"""Routes of the point-of-sale sales, a kassasystem through Accounted Connect (ports of src/app/api/pos-sales/**, webshops.api.06):

GET   /pos-sales/connections                   the connections, ended ones included, with their health and mapping
POST  /pos-sales/connections                   connect a venue GET /pos-sales/venues listed; the first fetch follows
POST  /pos-sales/connections/{id}/disconnect   end one: no more days are fetched; fetched and booked days stay
PATCH /pos-sales/connections/{id}/settings     the accounts its days are booked to; unbooked days are judged again
GET   /pos-sales/venues                        the venues open to the company
GET   /pos-sales/days                          the fetched business days, newest first, without receipts
GET   /pos-sales/days/{id}                     one day with its proposal
GET   /pos-sales/days/{id}/report              the day report (Dagsrapport kassa) as a PDF
POST  /pos-sales/days/{id}/book                book the day as its daily takings voucher
POST  /pos-sales/fetch                         "Hämta": fetch days now instead of waiting for the morning run
GET   /pos-sales/clearing-balance              the card and Swish money not yet in the bank

The rules live in pos_service, pos_book_day and pos_clearing_balance, shared with the operations. Only the book route posts.
"""

from collections.abc import Mapping
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.accounts.ops import attempt
from api.agent.service import session_failure_response
from api.auth.rate_limit_http import check_rate_limit
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import zod_output
from api.webshop_orders import pos_book_day, pos_clearing_balance, pos_day_report, pos_service
from api.webshop_orders.pos_evaluate import build_pos_day_entry
from api.webshop_orders.pos_schemas import (
  PosBookBodySchema,
  PosClearingBalanceQuerySchema,
  PosConnectBodySchema,
  PosDaysQuerySchema,
  PosFetchBodySchema,
  PosSettingsBodySchema,
)
from api.webshop_orders.pos_settings import resolve_pos_sales_settings
from api.webshop_orders.router import router
from api.worker import enqueue_job

FETCHES_PER_HOUR = 6
"""The provider allows ten calls an hour per venue; a person needs a handful."""


def _answer(ctx: RouteContext, outcome: Mapping[str, Any], *, status_code: int = 200) -> Response:
  if not outcome["ok"]:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  body = {"data": outcome["data"], **({"warnings": outcome["warnings"]} if outcome.get("warnings") else {})}
  return JSONResponse(jsonable_encoder(body), status_code=status_code)


@router.get("/pos-sales/connections", summary="List the point-of-sale connections", response_model=None)
@with_route_context("pos_sales.connections.list")
async def list_pos_connections(request: Request, ctx: RouteContext) -> Response:
  return _answer(ctx, await pos_service.list_pos_connections(ctx.session, ctx.company_id, include_ended=True, log=ctx.log))


@router.post("/pos-sales/connections", summary="Connect a point-of-sale venue", response_model=None, status_code=201)
@with_route_context("pos_sales.connect", require_write=True)
async def connect_pos_venue(request: Request, ctx: RouteContext) -> Response:
  """The first fetch runs right after the answer, so the days appear without waiting for the morning run. Nothing here books."""
  try:
    body = zod_output(await validate_body(request, PosConnectBodySchema, log=ctx.log, operation="pos_sales.connect"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await pos_service.connect_pos_venue(ctx.session, ctx.company_id, ctx.user.id, body, log=ctx.log)
  if outcome["ok"]:
    # Next's `after()` is an actor here.
    enqueue_job("webshop_orders.pos_first_fetch", str(outcome["data"]["connection"]["id"]))
  return _answer(ctx, outcome, status_code=201)


@router.post("/pos-sales/connections/{connection_id}/disconnect", summary="End a point-of-sale connection", response_model=None)
@with_route_context("pos_sales.disconnect", require_write=True)
async def disconnect_pos_connection(request: Request, ctx: RouteContext, connection_id: str) -> Response:
  return _answer(ctx, await pos_service.disconnect_pos_connection(ctx.session, ctx.company_id, ctx.user.id, {"connection_id": connection_id}, log=ctx.log))


@router.patch("/pos-sales/connections/{connection_id}/settings", summary="Change the accounts a till books to", response_model=None)
@with_route_context("pos_sales.settings.update", require_write=True)
async def update_pos_settings(request: Request, ctx: RouteContext, connection_id: str) -> Response:
  """Booked days never change."""
  try:
    body = zod_output(await validate_body(request, PosSettingsBodySchema, log=ctx.log, operation="pos_sales.settings.update"))
  except ValidationFailed as failed:
    return failed.response
  input_ = {"connection_id": connection_id, "settings": body["settings"]}
  return _answer(ctx, await pos_service.update_pos_sales_settings(ctx.session, ctx.company_id, ctx.user.id, input_, log=ctx.log))


@router.get("/pos-sales/venues", summary="List the venues open to the company", response_model=None)
@with_route_context("pos_sales.venues.list")
async def list_pos_venues(request: Request, ctx: RouteContext) -> Response:
  return _answer(ctx, await pos_service.list_available_pos_venues(ctx.session, ctx.company_id, log=ctx.log))


@router.get("/pos-sales/days", summary="List the point-of-sale days", response_model=None)
@with_route_context("pos_sales.days.list")
async def list_pos_days(request: Request, ctx: RouteContext) -> Response:
  try:
    query = zod_output(validate_query(request.query_params, PosDaysQuerySchema, log=ctx.log, operation="pos_sales.days.list"))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await pos_service.list_pos_sales_days(ctx.session, ctx.company_id, query, log=ctx.log))


@router.get("/pos-sales/days/{day_id}", summary="Get a point-of-sale day", response_model=None)
@with_route_context("pos_sales.day.get")
async def get_pos_day(request: Request, ctx: RouteContext, day_id: str) -> Response:
  return _answer(ctx, await pos_service.get_pos_sales_day(ctx.session, ctx.company_id, {"day_id": day_id}, log=ctx.log))


async def _booked_voucher(ctx: RouteContext, entry_id: str) -> tuple[list[dict[str, Any]] | None, str | None]:
  """The booked voucher's own lines and its label."""
  scope = {"e": entry_id, "c": str(ctx.company_id)}
  entry = (
    await attempt(
      ctx.session,
      "SELECT voucher_series, voucher_number FROM journal_entries WHERE id = CAST(:e AS uuid) AND company_id = CAST(:c AS uuid)",
      scope,
    )
  ).first
  if entry is None:
    return None, None
  lines = await attempt(
    ctx.session,
    """SELECT account_number, debit_amount, credit_amount, line_description FROM journal_entry_lines
        WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY coalesce(sort_order, 0)""",
    scope,
  )
  return lines.rows, format_voucher(entry) if entry["voucher_series"] and entry["voucher_number"] else None


@router.get("/pos-sales/days/{day_id}/report", summary="Get a day report as a PDF", response_model=None)
@with_route_context("pos_sales.day.report")
async def get_pos_day_report(request: Request, ctx: RouteContext, day_id: str) -> Response:
  """Rendered on demand: the booked voucher's own lines once the day is booked, the proposal before. The copy archived on the
  verifikat at booking is the underlag; this is the view of it, and of an unbooked day, for review."""
  loaded = await pos_book_day.load_day_and_connection(ctx.session, ctx.company_id, day_id)
  if loaded is None:
    return error_response_from_code("POS_DAY_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  day, connection = loaded
  lines: Any
  if day["journal_entry_id"]:
    lines, voucher_label = await _booked_voucher(ctx, day["journal_entry_id"])
  else:
    proposal = build_pos_day_entry(day["day"], resolve_pos_sales_settings(connection["settings"]))
    lines, voucher_label = (None if proposal.problems else proposal.lines), None
  settings = await attempt(ctx.session, "SELECT company_name, org_number FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(ctx.company_id)})
  company = settings.first or {}
  pdf = await pos_day_report.render_pos_day_report(
    pos_day_report.PosDayReportInput(
      day=day["day"],
      venue_name=connection["venue_name"],
      provider_name=connection["provider_name"],
      company_name=company.get("company_name"),
      org_number=company.get("org_number"),
      fetched_at=day["fetched_at"],
      raw_sha256=day["raw_sha256"],
      lines=lines,
      voucher_label=voucher_label,
      generated_at=today_iso_stockholm(),
    )
  )
  return file_response(
    pdf,
    filename=pos_day_report.pos_day_report_filename(day["day"]["businessDate"], connection["venue_name"]),
    content_type="application/pdf",
    disposition="inline",
    cache_control="private, no-store",
  )


@router.post("/pos-sales/days/{day_id}/book", summary="Book a point-of-sale day", response_model=None)
@with_route_context("pos_sales.day.book", require_write=True)
async def book_pos_day(request: Request, ctx: RouteContext, day_id: str) -> Response:
  """The lines are the server's, from the stored day and the connection's mapping; expected_raw_sha256 pins the version of the day
  the person reviewed."""
  try:
    body = zod_output(await validate_body(request, PosBookBodySchema, log=ctx.log, operation="pos_sales.day.book"))
  except ValidationFailed as failed:
    return failed.response
  log = ctx.log.bind(dayId=day_id)
  return _answer(ctx, await pos_book_day.book_pos_sales_day(ctx.session, ctx.company_id, ctx.user.id, {"day_id": day_id, **body}, log=log))


@router.post("/pos-sales/fetch", summary="Fetch point-of-sale days now", response_model=None)
@with_route_context("pos_sales.fetch", require_write=True)
async def fetch_pos_days(request: Request, ctx: RouteContext) -> Response:
  """The given closed days, or the regular plan. Nothing is booked."""
  try:
    body = zod_output(await validate_body(request, PosFetchBodySchema, log=ctx.log, operation="pos_sales.fetch"))
  except ValidationFailed as failed:
    return failed.response
  limited = await check_rate_limit(prefix="pos_sales:fetch", identifier=str(ctx.company_id), max_requests=FETCHES_PER_HOUR, window_ms=60 * 60 * 1000)
  if limited.response is not None:
    return limited.response
  return _answer(ctx, await pos_service.fetch_pos_sales_days(ctx.session, ctx.company_id, ctx.user.id, body, log=ctx.log))


@router.get("/pos-sales/clearing-balance", summary="Get the till money not yet in the bank", response_model=None)
@with_route_context("pos_sales.clearing_balance")
async def get_pos_clearing_balance(request: Request, ctx: RouteContext) -> Response:
  try:
    query = zod_output(validate_query(request.query_params, PosClearingBalanceQuerySchema, log=ctx.log, operation="pos_sales.clearing_balance"))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await pos_clearing_balance.get_pos_clearing_balance(ctx.session, ctx.company_id, as_of=query.get("as_of"), log=ctx.log))
