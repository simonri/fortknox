"""Routes of the webshop orders' files (ports of src/app/api/webshop-orders/**, webshops.api.06):

POST /webshop-orders/kustom-settlement     read a Kustom settlement report onto the Orders page; books nothing
GET  /webshop-orders/oss-underlag          the OSS underlag of a calendar quarter
GET  /webshop-orders/oss-underlag/xlsx     the same as a workbook; Swedish headers, as Skatteverket's form
GET  /webshop-orders/{order_id}/underlag   the orderunderlag PDF, rendered on the fly; nothing is stored
POST /webshop-orders/{order_id}/underlag   archive a booked order's missing orderunderlag
"""

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.accounts.ops import attempt, db_message
from api.agent.service import session_failure_response
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.api_schemas.banking import OssUnderlagQuerySchema
from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.http import private_no_store
from api.common.js_json import js_number
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import zod_output
from api.currency.currency_utils import is_kronor_currency
from api.money import to_double
from api.reports.xlsx_export import date_column, decimal_column, integer_column, parse_cell_date, report_to_workbook, text_column, xlsx_filename
from api.sie.shared.encoding import decode_file_content
from api.webshop_orders import ingest, order_underlag, oss_underlag
from api.webshop_orders.book_order import load_webshop_order
from api.webshop_orders.ensure_order_underlag import OrderUnderlagRefused, ensure_webshop_order_underlag
from api.webshop_orders.kustom_settlement import KustomRefused, kustom_import, kustom_order_numbers, parse_kustom_settlement_report
from api.webshop_orders.router import router

MAX_BYTES = 10 * 1024 * 1024
SHOP_FEEDS = ["woocommerce", "shopify"]
"""The shop feeds a Kustom Checkout sale can also arrive through."""
LOOKUP_CHUNK = 100

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.post("/webshop-orders/kustom-settlement", summary="Read a Kustom settlement report onto the Orders page", response_model=None)
@with_route_context("webshop_orders.kustom_settlement", require_write=True)
async def import_kustom_settlement(request: Request, ctx: RouteContext) -> Response:
  """multipart/form-data `file`: the report's sales as orders and its returns as refunds, through the write the shop feeds use. The
  same file read twice changes nothing (rows are keyed by Kustom's capture and refund ids). Answers with the payout as the report
  states it, so the user can book the payout's bank row against 1686.

  A sale the shop's own feed already has, by order number, is held rather than imported bookable: booking both would double the
  revenue and the VAT."""
  file = (await request.form()).get("file")
  if not isinstance(file, UploadFile):
    return error_response_from_code("KUSTOM_SETTLEMENT_NO_FILE", ctx.log, request_id=ctx.request_id)
  content = await file.read()
  if len(content) > MAX_BYTES:
    return error_response_from_code("KUSTOM_SETTLEMENT_TOO_LARGE", ctx.log, request_id=ctx.request_id)
  log = ctx.log.bind(filename=file.filename, sizeBytes=len(content))
  report = parse_kustom_settlement_report(decode_file_content(content))
  if isinstance(report, KustomRefused):
    return error_response_from_code(report.code, log, request_id=ctx.request_id)

  numbers = kustom_order_numbers(report)
  known_elsewhere: set[str] = set()
  for i in range(0, len(numbers), LOOKUP_CHUNK):
    found = await attempt(
      ctx.session,
      """SELECT order_number FROM webshop_orders
          WHERE company_id = CAST(:c AS uuid) AND platform = ANY(CAST(:feeds AS text[])) AND order_number = ANY(CAST(:numbers AS text[]))""",
      {"c": str(ctx.company_id), "feeds": SHOP_FEEDS, "numbers": numbers[i : i + LOOKUP_CHUNK]},
    )
    if found.error is not None:
      log.error("kustom settlement shop-feed lookup failed", error=db_message(found.error))
      return error_response_from_code("KUSTOM_SETTLEMENT_IMPORT_FAILED", log, request_id=ctx.request_id)
    known_elsewhere.update(row["order_number"] for row in found.rows)

  imported = kustom_import(report, known_elsewhere)
  result = await ingest.upsert_webshop_orders(ctx.session, ctx.company_id, ctx.user.id, imported.rows)
  if result.errors > 0:
    log.error("kustom settlement rows not saved", errors=result.errors, firstError=result.first_error)
    return error_response_from_code("KUSTOM_SETTLEMENT_IMPORT_FAILED", log, request_id=ctx.request_id)
  return JSONResponse(
    jsonable_encoder(
      {
        "data": {
          "payout": imported.payout,
          "sales": sum(1 for row in imported.rows if row["row_type"] == "order"),
          "refunds": sum(1 for row in imported.rows if row["row_type"] == "refund"),
          "inserted": result.inserted,
          "updated": result.updated,
          "unchanged": result.unchanged,
          "frozen_flagged": result.frozen_flagged,
          "sales_held": imported.sales_held,
          "returns_held": imported.returns_held,
          "returns_left_out": imported.returns_left_out,
        }
      }
    )
  )


async def _oss_underlag(request: Request, ctx: RouteContext, operation: str) -> dict[str, Any] | Response:
  try:
    query = zod_output(validate_query(request.query_params, OssUnderlagQuerySchema, log=ctx.log, operation=operation))
  except ValidationFailed as failed:
    return failed.response
  outcome = await oss_underlag.get_oss_underlag(ctx.session, ctx.company_id, ctx.user.id, query, log=ctx.log)
  if not outcome["ok"]:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  data: dict[str, Any] = outcome["data"]
  return data


@router.get("/webshop-orders/oss-underlag", summary="Get the OSS underlag of a quarter", response_model=None)
@with_route_context("webshop_orders.oss_underlag")
async def get_oss_underlag(request: Request, ctx: RouteContext) -> Response:
  underlag = await _oss_underlag(request, ctx, "webshop_orders.oss_underlag")
  return underlag if isinstance(underlag, Response) else JSONResponse(jsonable_encoder({"data": underlag}))


def _voucher_sheet(name: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
  return {
    "name": name,
    "columns": [
      text_column("Verifikat"),
      date_column("Datum"),
      text_column("Beskrivning"),
      decimal_column("Försäljning (SEK)"),
      decimal_column("Moms (SEK)"),
    ],
    "rows": rows,
    "map_row": lambda row: [format_voucher(row), parse_cell_date(row["entry_date"]), row["description"], row["net_sek"], row["vat_sek"]],
  }


def oss_underlag_sheets(underlag: dict[str, Any]) -> list[dict[str, Any]]:
  """The declaration's figures per country and rate, the corrections, the OSS verifikat it does not cover, the refunds it took off
  the quarter, and the ECB rates used."""
  return [
    {
      "name": f"OSS {underlag['period']['label']}",
      "columns": [
        text_column("Land"),
        decimal_column("Momssats (%)"),
        decimal_column("Försäljning exkl. moms (EUR)"),
        decimal_column("Moms (EUR)"),
        decimal_column("Försäljning exkl. moms (SEK)"),
        decimal_column("Moms (SEK)"),
        integer_column("Ordrar"),
        integer_column("Verifikat"),
        text_column("Kontroll"),
      ],
      "rows": underlag["rows"],
      "map_row": lambda row: [
        row["country"],
        row["vat_rate"],
        row["net_eur"],
        row["vat_eur"],
        row["net_sek"],
        row["vat_sek"],
        row["order_count"],
        row["voucher_count"],
        "Momsen stämmer inte med momssatsen" if row["rate_mismatch"] else None,
      ],
    },
    {
      "name": "Rättelser",
      "columns": [
        text_column("Land"),
        text_column("Kvartal som rättas"),
        decimal_column("Moms (EUR)"),
        decimal_column("Moms (SEK)"),
        integer_column("Återbetalningar"),
        integer_column("Verifikat"),
      ],
      "rows": underlag["corrections"],
      "map_row": lambda row: [row["country"], row["period"]["label"], row["vat_eur"], row["vat_sek"], row["refund_count"], row["voucher_count"]],
    },
    _voucher_sheet("Ej i underlaget", underlag["unaccounted"]),
    _voucher_sheet("Avräknade återbetalningar", underlag["refund_vouchers"]),
    {
      "name": "ECB-kurser",
      # The rate as text: ECB quotes four decimals, a money column shows two.
      "columns": [text_column("Valuta"), date_column("Kurs för"), text_column("Enheter per euro"), date_column("Publicerad")],
      "rows": underlag["rates"],
      "map_row": lambda rate: [
        rate["currency"],
        parse_cell_date(rate["for_date"]),
        None if rate["rate"] is None else js_number(to_double(rate["rate"])),
        parse_cell_date(rate["rate_date"]) if rate["rate_date"] else None,
      ],
    },
  ]


@router.get("/webshop-orders/oss-underlag/xlsx", summary="Get the OSS underlag of a quarter as a workbook", response_model=None)
@with_route_context("webshop_orders.oss_underlag.xlsx")
async def get_oss_underlag_xlsx(request: Request, ctx: RouteContext) -> Response:
  underlag = await _oss_underlag(request, ctx, "webshop_orders.oss_underlag.xlsx")
  if isinstance(underlag, Response):
    return underlag
  company = await attempt(ctx.session, "SELECT company_name FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(ctx.company_id)})
  name = (company.first or {}).get("company_name") or ""
  return file_response(
    await report_to_workbook(oss_underlag_sheets(underlag)),
    filename=xlsx_filename("oss-underlag", name, underlag["period"]["end"]),
    content_type=_XLSX,
  )


@router.get("/webshop-orders/{order_id}/underlag", summary="Preview an order's orderunderlag", response_model=None)
@with_route_context("webshop_order.underlag.preview")
async def preview_order_underlag(request: Request, ctx: RouteContext, order_id: str) -> Response:
  """The PDF booking archives, from the same renderer, so the booking dialog can show what will land on the verifikat. Refused while
  a non-SEK row has no SEK conversion: the booking dialog blocks the same rows."""
  order = await load_webshop_order(ctx.session, ctx.company_id, order_id)
  if order is None:
    return private_no_store(error_response_from_code("WEBSHOP_ORDER_NOT_FOUND", ctx.log, request_id=ctx.request_id))
  if not is_kronor_currency(order["currency"]) and order["total_sek"] is None:
    return private_no_store(
      error_response_from_code("WEBSHOP_ORDER_FX_UNRESOLVED", ctx.log, request_id=ctx.request_id, details={"currency": order["currency"]})
    )
  try:
    rendered = await order_underlag.render_webshop_order_underlag_pdf(ctx.session, ctx.company_id, order)
  except Exception as err:
    ctx.log.error("order underlag preview render failed", error=repr(err), orderId=order_id)  # noqa: TRY400
    return private_no_store(error_response_from_code("WEBSHOP_ORDER_UNDERLAG_FAILED", ctx.log, request_id=ctx.request_id))
  return file_response(rendered.bytes, filename=rendered.filename, content_type="application/pdf", disposition="inline", cache_control="private, no-store")


_REFUSAL_CODES = {"not_found": "WEBSHOP_ORDER_NOT_FOUND", "not_booked": "WEBSHOP_ORDER_NOT_BOOKED", "failed": "WEBSHOP_ORDER_UNDERLAG_FAILED"}


@router.post("/webshop-orders/{order_id}/underlag", summary="Archive a booked order's missing orderunderlag", response_model=None)
@with_route_context("webshop_order.underlag.archive", require_write=True)
async def archive_order_underlag(request: Request, ctx: RouteContext, order_id: str) -> Response:
  """Booking never fails on the PDF, so a verifikat can lack it. A repeat answers already_attached instead of filing a second copy.
  Attaches a document; the posted entry itself is untouched."""
  outcome = await ensure_webshop_order_underlag(ctx.session, ctx.company_id, ctx.user.id, order_id, ctx.log)
  if isinstance(outcome, OrderUnderlagRefused):
    details = {"journal_entry_id": outcome.journal_entry_id} if outcome.kind == "failed" else None
    return error_response_from_code(_REFUSAL_CODES[outcome.kind], ctx.log, request_id=ctx.request_id, details=details)
  return JSONResponse(
    {
      "data": {
        "journal_entry_id": outcome.journal_entry_id,
        "document_id": outcome.document_id,
        "already_attached": outcome.already_attached,
      }
    }
  )
