"""The routes of the result across two dimensions (ports of src/app/api/reports/dimension-cross/** and
src/lib/reports/dimension-cross-request.ts): dim_a's values as rows, dim_b's as columns, one amount per cell.

GET /reports/dimension-cross, /xlsx, /pdf  ?period_id, ?dim_a, ?dim_b, ?account_from with ?account_to (the measure; default the
                                           whole result), ?from_date, ?to_date
GET /reports/dimension-cross/lines         ?code_a, ?code_b (blank: the "(Utan dimension)" row or column), and the page's `next`
"""

import re
from collections.abc import Mapping
from typing import Any, NamedTuple

from fastapi import Request
from starlette.responses import Response

from api.common.file_response import file_response
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.reports import dimension_cross, operational_report_pdf
from api.reports.balance_endpoints import SETTINGS_MISSING
from api.reports.date_range import DateRangeError, parse_report_date_range
from api.reports.dimension_cross import DimensionCrossCursor, DimensionCrossNotReadyError, DimensionCrossScope
from api.reports.endpoints import data_response, plain_error, refused, router, search_param
from api.reports.repository import ReportRepository
from api.reports.xlsx_export import XLSX_CONTENT_TYPE, currency_column, report_to_workbook, text_column, xlsx_filename

__all__ = ["router"]

_UNTAGGED = "(Utan dimension)"


class LineCursor(NamedTuple):
  """The last line shown, as a page's `next` returned it."""

  date: str
  voucher_number: int
  line_id: str


class LineCursorError(ValueError):
  """Half a cursor, or a malformed one; str() is the 400's text."""


def parse_line_cursor(request: Request) -> LineCursor | None:
  """after_date, after_voucher and after_line, or None without any."""
  day, voucher, line = (search_param(request, name) for name in ("after_date", "after_voucher", "after_line"))
  if not (day or voucher or line):
    return None
  if not day or not is_iso_date_shaped(day) or not voucher or not re.fullmatch(r"[0-9]+", voucher) or not line or not is_uuid(line):
    raise LineCursorError("after_date, after_voucher and after_line go together")
  return LineCursor(day, int(voucher), line)


@router.get("/reports/dimension-cross", summary="The result across two dimensions", response_model=None)
@with_route_context("report.dimension_cross")
async def get_dimension_cross(request: Request, ctx: RouteContext) -> Response:
  asked = await _read_request(request, ctx)
  if isinstance(asked, Response):
    return asked
  try:
    return data_response(await dimension_cross.generate_dimension_cross(ctx.session, ctx.company_id, *asked))
  except Exception as error:
    return _failure(ctx, error, "dimension cross report")


@router.get("/reports/dimension-cross/lines", summary="The lines behind one cell, a page at a time", response_model=None)
@with_route_context("report.dimension_cross.lines")
async def get_dimension_cross_lines(request: Request, ctx: RouteContext) -> Response:
  asked = await _read_request(request, ctx)
  if isinstance(asked, Response):
    return asked
  try:
    after = parse_line_cursor(request)
  except LineCursorError as error:
    return plain_error(str(error), 400)
  try:
    page = await dimension_cross.fetch_dimension_cross_lines(
      ctx.session,
      ctx.company_id,
      *asked,
      code_a=search_param(request, "code_a"),
      code_b=search_param(request, "code_b"),
      after=DimensionCrossCursor(*after) if after else None,
    )
  except Exception as error:
    return _failure(ctx, error, "dimension cross lines")
  return data_response(page)


@router.get("/reports/dimension-cross/xlsx", summary="The result across two dimensions as xlsx", response_model=None)
@with_route_context("report.dimension_cross_xlsx", require_complete_ledger=True)
async def get_dimension_cross_xlsx(request: Request, ctx: RouteContext) -> Response:
  asked = await _read_request(request, ctx)
  if isinstance(asked, Response):
    return asked
  try:
    report = await dimension_cross.generate_dimension_cross(ctx.session, ctx.company_id, *asked)
    company_name = await ReportRepository(ctx.session).company_name(ctx.company_id)
    workbook = await report_to_workbook([_sheet(report)])
  except Exception as error:
    return _failure(ctx, error, "dimension cross xlsx")
  filename = xlsx_filename("resultat-per-tva-dimensioner", company_name, report["period"]["end"])
  return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)


@router.get("/reports/dimension-cross/pdf", summary="The result across two dimensions as a PDF", response_model=None)
@with_route_context("report.dimension_cross.pdf", require_complete_ledger=True)
async def get_dimension_cross_pdf(request: Request, ctx: RouteContext) -> Response:
  asked = await _read_request(request, ctx)
  if isinstance(asked, Response):
    return asked
  company = await ReportRepository(ctx.session).company_settings(ctx.company_id)
  if company is None:
    return plain_error(SETTINGS_MISSING, 404)
  try:
    report = await dimension_cross.generate_dimension_cross(ctx.session, ctx.company_id, *asked)
    note = dimension_cross.dimension_cross_measure_note(report)
    pdf = await operational_report_pdf.render_dimension_cross_pdf(report, company, measure_note=note)
  except Exception as error:
    return _failure(ctx, error, "dimension cross pdf")
  filename = f"resultat-per-tva-dimensioner-{report['period']['start']}--{report['period']['end']}.pdf"
  return file_response(pdf, filename=filename, content_type="application/pdf")


async def _read_request(request: Request, ctx: RouteContext) -> tuple[str, DimensionCrossScope] | Response:
  """readDimensionCrossRequest: the period and the scope of the report, or the refusal."""
  period_id = search_param(request, "period_id")
  if not period_id:
    return refused(ctx, "REPORT_PERIOD_REQUIRED")
  dim_a, dim_b = (search_param(request, name) or "" for name in ("dim_a", "dim_b"))
  account_from, account_to = (search_param(request, name) for name in ("account_from", "account_to"))
  if invalid := dimension_cross.dimension_cross_axes_error(dim_a, dim_b, account_from, account_to):
    return plain_error(invalid, 400)
  period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, period_id)
  if period is None:
    return plain_error("Fiscal period not found", 404)
  try:
    chosen = parse_report_date_range(request.query_params, period)
  except DateRangeError as error:
    return plain_error(str(error), 400)
  return period_id, DimensionCrossScope(
    dim_a=dim_a, dim_b=dim_b, account_from=account_from, account_to=account_to, from_date=chosen.from_date, to_date=chosen.to_date
  )


def _failure(ctx: RouteContext, error: Exception, what: str) -> Response:
  """dimensionCrossFailure: a failed generation as the routes answer it."""
  if isinstance(error, DimensionCrossNotReadyError):
    return refused(ctx, "REPORT_NOT_READY")
  ctx.log.error(f"{what} failed", error=str(error))
  return refused(ctx, "REPORT_GENERATION_FAILED")


def _label(value: Mapping[str, Any]) -> str:
  if value["code"] is None:
    return _UNTAGGED
  return f"{value['code']} {value['name']}" if value["name"] else value["code"]


def _sheet(report: Mapping[str, Any]) -> dict[str, Any]:
  """Dimension A down, B across, as the page shows it, with Totalt last. The window and the accounts ride as the first rows."""
  blank = [None] * (len(report["columns"]) + 1)
  name_a, name_b = report["dim_a"]["name"], report["dim_b"]["name"]
  rows: list[list[Any]] = [
    [f"Period: {report['period']['start']} till {report['period']['end']}", *blank],
    [dimension_cross.dimension_cross_measure_note(report), *blank],
    *([_label(row), *cells, total] for row, cells, total in zip(report["rows"], report["cells"], report["row_totals"], strict=True)),
    ["Totalt", *report["column_totals"], report["total"]],
  ]
  columns = [text_column(f"{name_a} / {name_b}"), *(currency_column(_label(c)) for c in report["columns"]), currency_column("Totalt")]
  return {"name": f"{name_a} x {name_b}"[:31], "columns": columns, "rows": rows, "map_row": lambda row: row}
