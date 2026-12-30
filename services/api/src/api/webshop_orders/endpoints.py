"""Routes of the webshop orders (ports of src/app/api/webshop-orders/**, webshops.api.01):

GET    /webshop-orders                            the Orders page's rows, with the stores of its filter
GET    /webshop-orders/settings                   per-store booking settings: payment methods and country rules
PUT    /webshop-orders/settings                   save either part of them
POST   /webshop-orders/bulk-book                  book N rows, each as its own verifikat (bulk_book.py)
POST   /webshop-orders/{order_id}/book            book the row as a verifikat with the user's lines
POST   /webshop-orders/{order_id}/create-invoice  a pre-filled draft kundfaktura (create_invoice.py)
POST   /webshop-orders/{order_id}/mark-booked     booked outside the integration, or voided (makulerad)
DELETE /webshop-orders/{order_id}/mark-booked     undo either mark

A path id that is not a uuid names no order: 404, after the body's 400, as PostgREST's cast error read in the TS.
"""

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.accounts.ops import attempt, db_message
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import bookkeeping_error_response
from api.common.api_schemas.banking import (
  BookWebshopOrderSchema,
  BulkBookWebshopOrdersSchema,
  CreateInvoiceFromWebshopOrderSchema,
  MarkWebshopOrderBookedSchema,
  WebshopOrdersListQuerySchema,
  WebshopStoreSettingsUpdateSchema,
)
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_json import js_stringify
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import zod_output
from api.invoices.insert_row import update_returning
from api.webshop_orders import order_file_endpoints, pos_endpoints  # noqa: F401 - registers the file and point-of-sale routes on `router`
from api.webshop_orders.book_order import book_webshop_order, load_webshop_order
from api.webshop_orders.booking_status import WEBSHOP_ORDER_CANCELLED_STATUS, is_cancelled_in_store, is_cancelled_without_refund, where_webshop_order_booked
from api.webshop_orders.bulk_book import bulk_book_webshop_orders
from api.webshop_orders.country_rule_settings import prepare_country_rules
from api.webshop_orders.create_invoice import create_invoice_from_webshop_order
from api.webshop_orders.released_booking import read_company_released_webshop_bookings, read_released_webshop_bookings
from api.webshop_orders.router import router
from api.webshop_orders.stores import list_webshop_stores

DEFAULT_LIMIT = 50

# The claim every mark makes: an order booked, invoiced or marked since the read is left alone.
OPEN_ROW = ("journal_entry_id", "invoice_id", "manually_booked_at")


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


@router.get("/webshop-orders", summary="List webshop orders", response_model=None)
@with_route_context("webshop_order.list")
async def list_webshop_orders(request: Request, ctx: RouteContext) -> Response:
  """The rows of the Orders page, with a store facet for the per-shop filter. Refund rows are returned inline and grouped
  client-side under their parent. booking_released says whether a storno released the row from the verifikat it names."""
  try:
    query = zod_output(validate_query(request.query_params, WebshopOrdersListQuerySchema, log=ctx.log, operation="webshop_order.list"))
  except ValidationFailed as failed:
    return failed.response

  def failed_read(message: str, error: Exception) -> Response:
    ctx.log.error(message, error=repr(error))
    return error_response(error, ctx.log, request_id=ctx.request_id)

  conditions = ["company_id = CAST(:c AS uuid)"]
  params: dict[str, Any] = {"c": str(ctx.company_id), "limit": query.get("limit", DEFAULT_LIMIT), "offset": query.get("offset", 0)}
  for column in ("platform", "store_scope", "status", "row_type"):
    if query.get(column):
      conditions.append(f"{column} = :{column}")
      params[column] = query[column]
  if query.get("paid"):
    conditions.append("is_paid = :paid")
    params["paid"] = query["paid"] == "paid"

  # The booked split needs the company's released verifikat before the query; without it, the page's own are read after.
  released: Collection[str] | None = None
  if query.get("booked"):
    try:
      released = await read_company_released_webshop_bookings(ctx.session, ctx.company_id)
    except Exception as err:
      return failed_read("failed to read released webshop bookings", err)
    booked_split, booked_params = where_webshop_order_booked(query["booked"], list(released))
    conditions.append(booked_split)
    params |= booked_params

  where = " AND ".join(conditions)
  page = await attempt(ctx.session, f"SELECT * FROM webshop_orders WHERE {where} ORDER BY order_date DESC, created_at DESC LIMIT :limit OFFSET :offset", params)
  if page.error is not None:
    return failed_read("failed to list webshop orders", page.error)
  total = await attempt(ctx.session, f"SELECT count(*) AS n FROM webshop_orders WHERE {where}", params)
  if total.error is not None:
    return failed_read("failed to list webshop orders", total.error)

  try:
    stores = await list_webshop_stores(ctx.session, ctx.company_id)
  except Exception as err:
    return failed_read("failed to build store facet", err)

  rows = [pg_row(r) for r in page.rows]
  if released is None:
    try:
      released = await read_released_webshop_bookings(ctx.session, ctx.company_id, [r["journal_entry_id"] for r in rows])
    except Exception as err:
      return failed_read("failed to read released webshop bookings", err)
  return _json({"data": [{**r, "booking_released": r["journal_entry_id"] in released} for r in rows], "count": total.rows[0]["n"], "stores": stores})


@router.get("/webshop-orders/settings", summary="Read webshop store settings", response_model=None)
@with_route_context("webshop_order.settings.read")
async def read_settings(request: Request, ctx: RouteContext) -> Response:
  """Per-store booking settings: the payment-method to account mapping and, for Shopify, the accounts per destination
  country. Both only shape the booking prefill and the bulk sweep; nothing here auto-books."""
  filters = {column: value for column in ("platform", "store_scope") if (value := request.query_params.get(column))}
  where = " AND ".join(["company_id = CAST(:c AS uuid)", *(f"{column} = :{column}" for column in filters)])
  read = await attempt(ctx.session, f"SELECT * FROM webshop_store_settings WHERE {where}", {"c": str(ctx.company_id), **filters})
  if read.error is not None:
    ctx.log.error("failed to read webshop store settings", error=db_message(read.error))
    return error_response(read.error, ctx.log, request_id=ctx.request_id)
  return _json({"data": [pg_row(r) for r in read.rows]})


@router.put("/webshop-orders/settings", summary="Save webshop store settings", response_model=None)
@with_route_context("webshop_order.settings.update", require_write=True)
async def update_webshop_settings(request: Request, ctx: RouteContext) -> Response:
  """Only the parts the request carries are written: the payment-method form and the country form save independently and
  must not reset each other."""
  try:
    body = zod_output(await validate_body(request, WebshopStoreSettingsUpdateSchema, log=ctx.log, operation="webshop_order.settings.update"))
  except ValidationFailed as failed:
    return failed.response

  # Country rules are checked against the chart before anything is stored, and the chart gets the preset accounts they name.
  if "country_account_rules" in body:
    refused = await prepare_country_rules(ctx.session, ctx.company_id, ctx.user.id, body["platform"], body["country_account_rules"], ctx.log)
    if refused is not None and refused.error is not None:
      ctx.log.error("failed to check webshop country rules", error=db_message(refused.error))
      return error_response(refused.error, ctx.log, request_id=ctx.request_id)
    if refused is not None:
      return error_response_from_code("WEBSHOP_COUNTRY_RULES_INVALID", ctx.log, request_id=ctx.request_id, details={"problems": refused.problems})

  parts = {column: js_stringify(body[column]) for column in ("payment_method_account_map", "country_account_rules") if column in body}
  saved = await attempt(
    ctx.session,
    f"""INSERT INTO webshop_store_settings (company_id, user_id, platform, store_scope, {", ".join(parts)})
        VALUES (CAST(:c AS uuid), CAST(:u AS uuid), :platform, :store_scope, {", ".join(f"CAST(:{column} AS jsonb)" for column in parts)})
        ON CONFLICT (company_id, platform, store_scope)
        DO UPDATE SET {", ".join(f"{column} = excluded.{column}" for column in ("user_id", *parts))}
        RETURNING *""",
    {"c": str(ctx.company_id), "u": str(ctx.user.id), "platform": body["platform"], "store_scope": body["store_scope"], **parts},
  )
  if saved.error is not None:
    ctx.log.error("failed to upsert webshop store settings", error=db_message(saved.error))
    return error_response(saved.error, ctx.log, request_id=ctx.request_id)
  return _json({"data": pg_row(saved.rows[0])})


@router.post("/webshop-orders/bulk-book", summary="Book several webshop orders", response_model=None)
@with_route_context("webshop_order.bulk_book", require_write=True)
async def bulk_book_orders(request: Request, ctx: RouteContext) -> Response:
  """Book the selected rows in one sweep, each as its own verifikat; partial failure is reported per order."""
  try:
    body = zod_output(await validate_body(request, BulkBookWebshopOrdersSchema, log=ctx.log, operation="webshop_order.bulk_book"))
  except ValidationFailed as failed:
    return failed.response
  return await bulk_book_webshop_orders(ctx, body)


@router.post("/webshop-orders/{order_id}/book", summary="Book a webshop order", response_model=None)
@with_route_context("webshop_order.book", require_write=True)
async def book_order(request: Request, ctx: RouteContext, order_id: str) -> Response:
  """Book one order/refund row as a verifikat with the (user-reviewed) lines of the dialog. The state is re-guarded here
  and everything goes through the engine; the flow is book_webshop_order, shared with the bulk endpoint step by step."""
  try:
    body = zod_output(await validate_body(request, BookWebshopOrderSchema, log=ctx.log, operation="webshop_order.book"))
  except ValidationFailed as failed:
    return failed.response

  outcome = await book_webshop_order(ctx.session, ctx.company_id, ctx.user.id, order_id, body, ctx.log)
  if outcome["ok"]:
    return _json(
      {
        "data": outcome["journal_entry"],
        "journal_entry_id": outcome["journal_entry_id"],
        "underlag_archived": outcome["underlag_archived"],
        "success": True,
      }
    )
  match outcome["kind"]:
    case "not_found":
      return error_response_from_code("WEBSHOP_ORDER_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    case "not_bookable":
      failure = outcome["failure"]
      details = {"details": failure["details"]} if failure.get("details") else {}
      return error_response_from_code(failure["code"], ctx.log, request_id=ctx.request_id, **details)
    case "fx_unresolved":
      return error_response_from_code("WEBSHOP_ORDER_FX_UNRESOLVED", ctx.log, request_id=ctx.request_id, details={"currency": outcome["currency"]})
    case "claimed_elsewhere":
      return error_response_from_code("WEBSHOP_ORDER_ALREADY_BOOKED", ctx.log, request_id=ctx.request_id)
    case "claim_error":
      return _json({"error": get_error_message(outcome["error"], context="transaction")}, 500)
  error = outcome["error"]
  typed = bookkeeping_error_response(error)
  if typed is not None:
    return typed
  verb = "draft" if outcome["stage"] == "draft" else "commit"
  ctx.log.error(f"failed to {verb} journal entry for webshop order", error=repr(error))
  return _json({"error": get_error_message(error, context="transaction")}, 400)


@router.post("/webshop-orders/{order_id}/create-invoice", summary="Create a draft invoice from a webshop order", response_model=None)
@with_route_context("webshop_order.create_invoice", require_write=True)
async def create_order_invoice(request: Request, ctx: RouteContext, order_id: str) -> Response:
  """Convert one order into a pre-filled DRAFT kundfaktura, reviewed and sent through the normal invoice flow."""
  try:
    body = zod_output(await validate_body(request, CreateInvoiceFromWebshopOrderSchema, log=ctx.log, operation="webshop_order.create_invoice"))
  except ValidationFailed as failed:
    return failed.response
  return await create_invoice_from_webshop_order(ctx, order_id, body)


@router.post("/webshop-orders/{order_id}/mark-booked", summary="Mark a webshop order as booked or voided", response_model=None)
@with_route_context("webshop_order.mark_booked", require_write=True)
async def mark_booked(request: Request, ctx: RouteContext, order_id: str) -> Response:
  """Mark one row as already booked/handled OUTSIDE the integration, so it leaves the "Att bokföra" list without a
  verifikat. An optional journal_entry_id records which posted verifikat covers the order; the link is informational, so
  the financial freeze deliberately does not apply. With voided: true the mark voids the row instead (Markera som
  makulerad): only an order the store reports cancelled with nothing refunded. The row is never deleted."""
  try:
    body = zod_output(await validate_body(request, MarkWebshopOrderBookedSchema, log=ctx.log, operation="webshop_order.mark_booked"))
  except ValidationFailed as failed:
    return failed.response
  entry_id = body.get("journal_entry_id")

  def refuse(code: str, **details: Any) -> Response:
    return error_response_from_code(code, ctx.log, request_id=ctx.request_id, **({"details": details} if details else {}))

  order = await load_webshop_order(ctx.session, ctx.company_id, order_id)
  if order is None:
    return refuse("WEBSHOP_ORDER_NOT_FOUND")
  if order["journal_entry_id"]:
    return refuse("WEBSHOP_ORDER_ALREADY_BOOKED", journal_entry_id=order["journal_entry_id"])
  if order["invoice_id"]:
    return refuse("WEBSHOP_ORDER_ALREADY_INVOICED", invoice_id=order["invoice_id"])

  if body.get("voided") is True:
    return await _void_order(ctx, order)
  # A voided row is not booked outside: marking it booked, or linking a verifikat to it, waits until the void is undone.
  if order["manually_voided"]:
    return refuse("WEBSHOP_ORDER_VOIDED")

  # Same open-twin gate as the book/create-invoice routes: marking the order while its money is an open row in the legacy
  # transactions inbox would hide the twin while it is still bookable there. A failed read passes, as in the TS.
  twin_id, _ = await _open_legacy_row(ctx, order)
  if twin_id:
    return refuse("WEBSHOP_ORDER_LEGACY_TRANSACTION_OPEN", transaction_id=twin_id)

  # The verifikat reference must be a real, posted entry in this company.
  if entry_id:
    read = await attempt(
      ctx.session,
      "SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": entry_id, "c": str(ctx.company_id)},
    )
    if read.first is None:
      return refuse("WEBSHOP_ORDER_MARK_ENTRY_NOT_FOUND", journal_entry_id=entry_id)
    if read.first["status"] != "posted":
      return refuse("WEBSHOP_ORDER_MARK_ENTRY_NOT_POSTED", journal_entry_id=entry_id, status=read.first["status"])

  if order["manually_booked_at"]:
    # Idempotent for a bare re-mark. A re-mark WITH a verifikat reference updates the link instead of silently dropping it.
    if not entry_id:
      return _json({"success": True, "already_marked": True})
    _, error = await _update_order(ctx, order["id"], {"manually_booked_journal_entry_id": entry_id}, where_null=("journal_entry_id", "invoice_id"))
    if error is not None:
      return _update_failed(ctx, "failed to update manual booking link", order["id"], error)
    return _json({"success": True, "already_marked": True, "link_updated": True})

  marked, error = await _update_order(ctx, order["id"], _mark(ctx, entry_id), where_null=OPEN_ROW)
  if error is not None:
    return _update_failed(ctx, "failed to mark webshop order as manually booked", order["id"], error)
  if not marked:
    # Raced: the row was booked, invoiced or marked concurrently.
    return refuse("WEBSHOP_ORDER_ALREADY_BOOKED")
  return _json({"success": True})


@router.delete("/webshop-orders/{order_id}/mark-booked", summary="Undo a manual mark", response_model=None)
@with_route_context("webshop_order.unmark_booked", require_write=True)
async def unmark_booked(ctx: RouteContext, order_id: str) -> Response:
  """Undo a manual mark, a void included. The mark created no accounting objects, so clearing it has no ledger side
  effects and the row simply returns to the to-book list."""
  cleared, error = await _update_order(
    ctx,
    order_id,
    {"manually_booked_at": None, "manually_booked_by": None, "manually_booked_journal_entry_id": None, "manually_voided": False},
  )
  if error is not None:
    return _update_failed(ctx, "failed to unmark webshop order", order_id, error)
  if not cleared:
    return error_response_from_code("WEBSHOP_ORDER_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return _json({"success": True})


async def _void_order(ctx: RouteContext, order: Mapping[str, Any]) -> Response:
  """voidOrder: void an order the store cancelled (Markera som makulerad). A row the store does not report cancelled is
  refused, and so is a cancelled order it refunded money on, whose payment and refund are booked instead."""

  def refuse(code: str, **details: Any) -> Response:
    return error_response_from_code(code, ctx.log, request_id=ctx.request_id, **({"details": details} if details else {}))

  if order["manually_booked_at"]:
    if order["manually_voided"]:
      return _json({"success": True, "already_marked": True})
    return refuse("WEBSHOP_ORDER_MANUALLY_BOOKED", manually_booked_at=order["manually_booked_at"])
  if not is_cancelled_in_store(order):
    return refuse("WEBSHOP_ORDER_NOT_CANCELLED", status=order["status"])
  if not is_cancelled_without_refund(order):
    return refuse("WEBSHOP_ORDER_CANCELLED_WITH_REFUND", refunded_total=float(order["refunded_total"]))
  # The booked mark's open-twin gate holds for a void too. A failed read is not "no open row": the void waits.
  twin_id, read_error = await _open_legacy_row(ctx, order)
  if read_error is not None:
    return _update_failed(ctx, "failed to read the legacy twin before a void", order["id"], read_error)
  if twin_id:
    return refuse("WEBSHOP_ORDER_LEGACY_TRANSACTION_OPEN", transaction_id=twin_id)

  # The store's state is checked again at the write: a sync that reopens or refunds the order in between leaves it unvoided.
  marked, error = await _update_order(
    ctx,
    order["id"],
    {**_mark(ctx, None), "manually_voided": True},
    where={"row_type": "order", "status": WEBSHOP_ORDER_CANCELLED_STATUS, "refunded_total": 0},
    where_null=OPEN_ROW,
  )
  if error is not None:
    return _update_failed(ctx, "failed to void webshop order", order["id"], error)
  if not marked:
    return refuse("WEBSHOP_ORDER_VOID_RACED")
  return _json({"success": True})


def _mark(ctx: RouteContext, entry_id: str | None) -> dict[str, Any]:
  return {"manually_booked_at": datetime.now(UTC).isoformat(), "manually_booked_by": str(ctx.user.id), "manually_booked_journal_entry_id": entry_id}


async def _open_legacy_row(ctx: RouteContext, order: Mapping[str, Any]) -> tuple[str | None, DBAPIError | None]:
  """The order's row in the legacy transactions inbox while it is still open work (the open_bank_rows view)."""
  if not order["legacy_transaction_id"]:
    return None, None
  read = await attempt(
    ctx.session,
    "SELECT id FROM open_bank_rows WHERE id = CAST(:t AS uuid) AND company_id = CAST(:c AS uuid)",
    {"t": order["legacy_transaction_id"], "c": str(ctx.company_id)},
  )
  return (str(read.first["id"]) if read.first is not None else None), read.error


async def _update_order(
  ctx: RouteContext, order_id: str, values: dict[str, Any], *, where: Mapping[str, Any] | None = None, where_null: tuple[str, ...] = ()
) -> tuple[bool, DBAPIError | None]:
  """Whether the conditional update matched the row, or the error it raised."""
  try:
    async with ctx.session.begin_nested():
      filters = {"id": order_id, "company_id": str(ctx.company_id), **(where or {})}
      rows = await update_returning(ctx.session, "webshop_orders", values, filters, "id", where_null=where_null)
  except DBAPIError as error:
    return False, error
  return bool(rows), None


def _update_failed(ctx: RouteContext, message: str, order_id: str, error: DBAPIError) -> Response:
  ctx.log.error(message, error=db_message(error), orderId=order_id)
  return error_response(error, ctx.log, request_id=ctx.request_id)
