"""The huvudbok's and the grundbok's pages (ports of src/app/api/reports/general-ledger/lines and journal-register/page):

GET /reports/general-ledger/lines    one account's lines with running balances, from the last line shown (?after_date,
                                     ?after_voucher, ?after_line). ?sort (date, voucher, debit or credit, with _asc or _desc),
                                     ?search and ?offset arrange the account's lines instead; every line keeps the balance it has
                                     in ledger order
GET /reports/journal-register/page   the verifikat in registration order, from the last one shown (?after_series, ?after_number,
                                     ?after_id); the first page has the period's totals
"""

import re

from fastapi import Request
from starlette.responses import Response

from api.common.invariants.account_number import is_account_number
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import js_length, js_trim
from api.reports import general_ledger, journal_register
from api.reports.balance_endpoints import PERIOD_ID_REQUIRED
from api.reports.date_range import DateRangeError, parse_report_date_range
from api.reports.dimension_cross_endpoints import LineCursorError, parse_line_cursor
from api.reports.dimension_filter import DimensionFilterError, parse_dimension_filter_params
from api.reports.endpoints import data_response, plain_error, refused, router, search_param
from api.reports.general_ledger_rows import parse_ledger_row_sort
from api.reports.repository import ReportRepository

__all__ = ["router"]

MAX_SEARCH_LENGTH = 200
"""A search is a few words or a number: a longer one is refused, which bounds the work per line."""


@router.get("/reports/general-ledger/lines", summary="One account's huvudbok lines, a page at a time", response_model=None)
@with_route_context("report.general_ledger.lines")
async def get_general_ledger_lines(request: Request, ctx: RouteContext) -> Response:
  period_id, account = search_param(request, "period_id"), search_param(request, "account")
  if not period_id:
    return refused(ctx, "REPORT_PERIOD_REQUIRED")
  if account is None or not is_account_number(account):
    return plain_error("account must be a four-digit account number", 400)
  sort_param, offset_param = (search_param(request, name) or None for name in ("sort", "offset"))
  search = js_trim(search_param(request, "search") or "") or None
  arranged = bool(sort_param or search or offset_param)
  try:
    after = parse_line_cursor(request)
    sort = parse_ledger_row_sort(sort_param)
    if sort_param and sort is None:
      return plain_error("sort must be date, voucher, debit or credit followed by _asc or _desc", 400)
    if search and js_length(search) > MAX_SEARCH_LENGTH:
      return plain_error(f"search must be at most {MAX_SEARCH_LENGTH} characters", 400)
    if offset_param and not re.fullmatch(r"[0-9]{1,7}", offset_param):
      return plain_error("offset must be a non-negative integer", 400)
    if arranged and after:
      return plain_error("after_date, after_voucher and after_line continue the ledger order; continue a sort or a search with offset", 400)
    dimensions = parse_dimension_filter_params(request)
    period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, period_id)
    if period is None:
      return refused(ctx, "PERIOD_NOT_FOUND")
    chosen = parse_report_date_range(request.query_params, period)
  except (LineCursorError, DimensionFilterError, DateRangeError) as error:
    return plain_error(str(error), 400)

  scope = {"dimensions": dimensions, "from_date": chosen.from_date, "to_date": chosen.to_date}
  try:
    if arranged:
      page = await general_ledger.generate_general_ledger_arranged_page(
        ctx.session, ctx.company_id, period_id, account, **scope, sort=sort, search=search, offset=int(offset_param or 0)
      )
    else:
      page = await general_ledger.generate_general_ledger_account_page(ctx.session, ctx.company_id, period_id, account, **scope, after=after)
  except Exception as error:
    ctx.log.error("general ledger account page failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return refused(ctx, "REPORT_GENERATION_FAILED")
  return data_response(page)


@router.get("/reports/journal-register/page", summary="The grundbok, a page at a time", response_model=None)
@with_route_context("report.journal_register.page")
async def get_journal_register_page(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  series, number, entry_id = (search_param(request, name) for name in ("after_series", "after_number", "after_id"))
  after = None
  if series is not None or number is not None or entry_id is not None:
    if not series or js_length(series) > 100 or not number or not re.fullmatch(r"[0-9]+", number) or not entry_id or not is_uuid(entry_id):
      return plain_error("after_series, after_number and after_id go together", 400)
    after = {"voucher_series": series, "voucher_number": int(number), "id": entry_id}
  return data_response(await journal_register.generate_journal_register_page(ctx.session, ctx.company_id, period_id, after=after))
