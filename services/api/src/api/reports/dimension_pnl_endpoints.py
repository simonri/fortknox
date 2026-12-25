"""The routes of Resultat per projekt / kostnadsställe and of the huvudbok's accounts (ports of
src/app/api/reports/dimension-pnl/** and general-ledger/accounts), registered on the reports router:

GET /reports/dimension-pnl, /reports/dimension-pnl/xlsx   ?dim_no (default 6, projekt), ?budget_id
GET /reports/general-ledger/accounts                      ?account_from, ?account_to, ?dim_no with ?dim_code
"""

from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.common.error_messages import UNDEFINED, get_error_message
from api.common.file_response import file_response
from api.common.route_context import RouteContext, with_route_context
from api.reports import dimension_pnl, general_ledger
from api.reports.date_range import DateRange, DateRangeError, parse_report_date_range
from api.reports.dimension_filter import DimensionFilterError, parse_dimension_filter_params
from api.reports.endpoints import data_response, plain_error, refused, router, search_param
from api.reports.report_budget import BudgetParamError, ReportBudgetError, budget_disclosure, parse_budget_param
from api.reports.repository import ReportRepository
from api.reports.xlsx_export import XLSX_CONTENT_TYPE, currency_column, report_to_workbook, text_column, xlsx_filename

__all__ = ["router"]


@router.get("/reports/dimension-pnl", summary="The result per project or cost centre, its values as columns", response_model=None)
@with_route_context("report.dimension_pnl")
async def get_dimension_pnl(request: Request, ctx: RouteContext) -> Response:
  report = await _dimension_pnl(request, ctx)
  return report if isinstance(report, Response) else data_response(report)


@router.get("/reports/dimension-pnl/xlsx", summary="The result per project or cost centre as xlsx", response_model=None)
@with_route_context("report.dimension_pnl_xlsx", require_complete_ledger=True)
async def get_dimension_pnl_xlsx(request: Request, ctx: RouteContext) -> Response:
  report = await _dimension_pnl(request, ctx)
  if isinstance(report, Response):
    return report
  company_name = await ReportRepository(ctx.session).company_name(ctx.company_id)
  if (report.get("budget") or {}).get("applied"):
    sheets = [_sheet(report, name, measure) for name, measure in (("Utfall", "actual"), ("Budget", "budget"), ("Avvikelse", "deviation"))]
  else:
    sheets = [_sheet(report, f"Resultat per {report['dimension']['name']}", "actual")]
  try:
    workbook = await report_to_workbook(sheets)
  except Exception as error:
    # A dimension named with a character no sheet name may hold.
    return _generation_failed(ctx, error)
  filename = xlsx_filename("resultat-per-dimension", company_name, report["period"]["end"])
  return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)


@router.get("/reports/general-ledger/accounts", summary="The huvudbok's accounts, with every line when the ledger is small", response_model=None)
@with_route_context("report.general_ledger.accounts")
async def get_general_ledger_accounts(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return refused(ctx, "REPORT_PERIOD_REQUIRED")
  try:
    dimensions = parse_dimension_filter_params(request)
    period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, period_id)
    chosen = parse_report_date_range(request.query_params, period) if period else DateRange()
  except (DimensionFilterError, DateRangeError) as error:
    return plain_error(str(error), 400)
  try:
    return data_response(
      await general_ledger.generate_general_ledger_overview(
        ctx.session,
        ctx.company_id,
        period_id,
        search_param(request, "account_from") or None,
        search_param(request, "account_to") or None,
        dimensions=dimensions,
        from_date=chosen.from_date,
        to_date=chosen.to_date,
      )
    )
  except Exception as error:
    # Logged only: the message can carry SQL and table names.
    ctx.log.error("general ledger overview failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return refused(ctx, "REPORT_GENERATION_FAILED")


async def _dimension_pnl(request: Request, ctx: RouteContext) -> dict[str, Any] | Response:
  """The report both routes answer with, or the refusal."""
  period_id = search_param(request, "period_id")
  if not period_id:
    return refused(ctx, "REPORT_PERIOD_REQUIRED")
  given = search_param(request, "dim_no")
  dim_no = "6" if given is None else given
  if not dimension_pnl.is_sie_dim_no(dim_no):
    return plain_error("dim_no must be an SIE dimension number", 400)
  period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, period_id)
  if period is None:
    return plain_error("Fiscal period not found", 404)
  try:
    chosen = parse_report_date_range(request.query_params, period)
    budget_id = parse_budget_param(request)
  except (DateRangeError, BudgetParamError) as error:
    return plain_error(str(error), 400)
  try:
    return await dimension_pnl.generate_dimension_pnl(
      ctx.session, ctx.company_id, period_id, dim_no, from_date=chosen.from_date, to_date=chosen.to_date, budget_id=budget_id
    )
  except ReportBudgetError as error:
    return refused(ctx, error.code)
  except Exception as error:
    return _generation_failed(ctx, error, periodId=period_id, dimNo=dim_no)


def _generation_failed(ctx: RouteContext, error: Exception, **where: str) -> Response:
  ctx.log.error("dimension pnl generation failed", error=str(error), **where)
  reason = get_error_message(error)
  return refused(ctx, "REPORT_GENERATION_FAILED", details={} if reason is UNDEFINED else {"reason": reason})


def _sheet(report: dict[str, Any], name: str, measure: dimension_pnl.DimensionPnlMeasure) -> dict[str, Any]:
  """One measure as a sheet. The window rides as the first body row: with a from-date the amounts are one quarter or month, and
  the file must say which."""
  view = dimension_pnl.dimension_pnl_measure(report, measure)
  blank = [None] * (len(report["columns"]) + 1)
  rows: list[list[Any]] = [[f"Period: {report['period']['start']} till {report['period']['end']}", "", "", *blank]]
  if budget_note := budget_disclosure(report.get("budget")):
    rows.append([budget_note, "", "", *blank])
  for group in view["groups"]:
    rows += [[group["class_label"], r["account_number"], r["account_name"], *r["values"], r["total"]] for r in group["rows"]]
  rows.append(["Resultat", "", "Beräknat resultat", *view["net_per_column"], view["net_total"]])
  headers = ["(Utan dimension)" if c["code"] is None else f"{c['code']} {c['name']}" if c["name"] else c["code"] for c in report["columns"]]
  columns = [text_column("Grupp"), text_column("Konto"), text_column("Benämning"), *(currency_column(h) for h in (*headers, "Totalt"))]
  return {"name": name[:31], "columns": columns, "rows": rows, "map_row": lambda row: row}
