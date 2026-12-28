"""The saldobalans (ports of src/app/api/reports/trial-balance/**), registered on the reports router:

GET /reports/trial-balance, /reports/trial-balance/xlsx          ?period_id (&from_date, &to_date inside it)
GET /reports/trial-balance/account/{account_number}/sources      ?fiscal_period_id: the lines behind an account's row, 500 a page
"""

import re
from collections.abc import Mapping
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.file_response import file_response
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.invariants.uuid import is_uuid
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.money import round_ore
from api.reports import data_status, general_ledger, trial_balance
from api.reports.balance_endpoints import PERIOD_ID_REQUIRED, PERIOD_UNREADABLE
from api.reports.date_range import DateRange, DateRangeError, parse_report_date_range
from api.reports.dimension_filter import DimensionFilterError, parse_dimension_filter_params
from api.reports.endpoints import data_response, plain_error, router, search_param, user_error
from api.reports.repository import ReportRepository
from api.reports.xlsx_export import XLSX_CONTENT_TYPE, currency_column, integer_column, report_to_workbook, text_column, xlsx_filename

__all__ = ["router"]

_PAGE_LIMIT = 500


@router.get("/reports/trial-balance", summary="The saldobalans, with how far its figures can be trusted", response_model=None)
@with_route_context("report.trial_balance")
async def get_trial_balance(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, period_id)
  chosen = DateRange()
  if period:
    try:
      chosen = parse_report_date_range(request.query_params, period)
    except DateRangeError as error:
      return plain_error(str(error), 400)
  try:
    report = await trial_balance.generate_trial_balance(
      ctx.session, ctx.company_id, period_id, closing_entry="include", from_date=chosen.from_date, to_date=chosen.to_date
    )
    # IB and UB carry every row from the period start, so the status covers the period start to to_date.
    status = await data_status.build_report_data_status(ctx.session, ctx.company_id, period_id=period_id, to_date=chosen.to_date)
  except Exception as error:
    return user_error(error)
  return JSONResponse(to_js_value({"data": report, "data_status": status}))


@router.get("/reports/trial-balance/xlsx", summary="The saldobalans as xlsx", response_model=None)
@with_route_context("report.trial_balance.xlsx", require_complete_ledger=True)
async def get_trial_balance_xlsx(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  repository = ReportRepository(ctx.session)
  period = await repository.fiscal_period(ctx.company_id, period_id)
  company_name = await repository.company_name(ctx.company_id)
  if period is None:
    return plain_error(PERIOD_UNREADABLE, 400)
  try:
    chosen = parse_report_date_range(request.query_params, period)
  except DateRangeError as error:
    return plain_error(str(error), 400)
  try:
    report = await trial_balance.generate_trial_balance(
      ctx.session, ctx.company_id, period_id, closing_entry="include", from_date=chosen.from_date, to_date=chosen.to_date
    )
    amounts = [f"{column}_{side}" for column in ("opening", "period", "closing") for side in ("debit", "credit")]
    workbook = await report_to_workbook(
      [
        {
          "name": "Saldobalans",
          "columns": [
            *(text_column("Konto"), text_column("Kontonamn"), integer_column("Klass")),
            *(currency_column(f"{label} {side}") for label in ("IB", "Period", "UB") for side in ("Debet", "Kredit")),
          ],
          "rows": report["rows"],
          "map_row": lambda row: [row["account_number"], row["account_name"], row["account_class"], *(row[key] for key in amounts)],
        }
      ]
    )
    # Named after the balansdag the UB columns stand on.
    filename = xlsx_filename("saldobalans", company_name, chosen.to_date or period["period_end"])
    return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)
  except Exception as error:
    return user_error(error)


@router.get("/reports/trial-balance/account/{account_number}/sources", summary="The verifikat behind an account's row", response_model=None)
@with_route_context("report.trial_balance.account_sources")
async def get_trial_balance_account_sources(request: Request, ctx: RouteContext, account_number: str) -> Response:
  """The account's lines in the huvudbok's order, under the filter and the range of the report whose row was opened. `next_cursor`
  is "<entry date>|<voucher number>|<line id>" of the last line when more follow."""
  period_id = search_param(request, "fiscal_period_id")
  if not period_id:
    return plain_error("fiscal_period_id is required", 400)
  try:
    dimensions = parse_dimension_filter_params(request)
  except DimensionFilterError as error:
    return plain_error(str(error), 400)
  repository = ReportRepository(ctx.session)
  chosen = DateRange()
  if "from_date" in request.query_params or "to_date" in request.query_params:
    period = await repository.fiscal_period(ctx.company_id, period_id)
    if period is None:
      return plain_error("Räkenskapsåret saknas", 404)
    try:
      chosen = parse_report_date_range(request.query_params, period)
    except DateRangeError as error:
      return plain_error(str(error), 400)
  account = await repository.account(ctx.company_id, account_number)
  if account is None:
    return plain_error("Konto saknas", 404)
  cursor = search_param(request, "cursor")
  after = _position(cursor) if cursor else None
  if cursor and after is None:
    return plain_error("Invalid cursor", 400)
  # One line more than the page, to know whether another follows.
  read = await general_ledger.get_general_ledger_account_page(
    ctx.session,
    ctx.company_id,
    period_id,
    account_number,
    from_date=chosen.from_date,
    to_date=chosen.to_date,
    dimensions=dimensions,
    after=after,
    limit=_PAGE_LIMIT + 1,
  )
  page = read["lines"][:_PAGE_LIMIT]
  last = page[-1] if len(read["lines"]) > _PAGE_LIMIT else None
  return data_response(
    {
      "account_number": account["account_number"],
      "account_name": account["account_name"],
      "lines": [_source_line(row) for row in page],
      "next_cursor": f"{last['entry_date']}|{last['voucher_number']}|{last['line_id']}" if last else None,
    }
  )


def _position(cursor: str) -> general_ledger.LedgerPosition | None:
  """A cursor without the line id, handed out before it was added, resumes after its whole date and voucher number."""
  day, voucher, line = [*cursor.split("|"), None, None][:3]
  if not is_iso_date_shaped(day) or not voucher or not re.fullmatch(r"[0-9]+", voucher) or (line is not None and not is_uuid(line)):
    return None
  return str(day), int(voucher), line


def _source_line(row: Mapping[str, Any]) -> dict[str, Any]:
  """A ReportSourceLine; `dimensions` only on a tagged line."""
  return {
    "journal_entry_id": row["journal_entry_id"],
    "voucher_number": row["voucher_number"],
    "voucher_series": row["voucher_series"] or "A",
    "date": row["entry_date"],
    "description": row["description"] or "",
    "debit": round_ore(row["debit_amount"] or 0),
    "credit": round_ore(row["credit_amount"] or 0),
    **({"dimensions": row["dimensions"]} if row["dimensions"] else {}),
  }
