"""The resultaträkning and resultatrapport routes (ports of src/app/api/reports/income-statement/** and resultatrapport/**),
registered on the reports router:

GET /reports/income-statement, /reports/income-statement/pdf, /reports/income-statement/xlsx    in uppställningsform
GET /reports/resultatrapport, /reports/resultatrapport/pdf, /reports/resultatrapport/xlsx       every account, ?budget_id to compare

All take ?period_id, ?from_date, ?to_date and ?dim_no with ?dim_code.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.error_messages import UNDEFINED, get_error_message
from api.common.file_response import file_response
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.money import from_double, to_double
from api.reports import data_status, financial_statement_pdf, income_statement, operational_report_pdf, resultatrapport
from api.reports.balance_endpoints import PDF_PERIOD_UNREADABLE, PERIOD_ID_REQUIRED, PERIOD_UNREADABLE, SETTINGS_MISSING
from api.reports.date_range import DateRange, DateRangeError, parse_report_date_range
from api.reports.dimension_filter import DimensionFilterError, dimension_filter_disclosure, dimension_filter_file_suffix, parse_dimension_filter_params
from api.reports.endpoints import data_response, plain_error, refused, router, search_param, user_error
from api.reports.latest_vouchers import LATEST_VOUCHERS_LABEL, format_latest_vouchers
from api.reports.report_budget import BudgetParamError, ReportBudgetError, budget_disclosure, parse_budget_param
from api.reports.repository import ReportRepository
from api.reports.xlsx_export import XLSX_CONTENT_TYPE, currency_column, percent_column, report_to_workbook, text_column, xlsx_filename

__all__ = ["router"]


@router.get("/reports/income-statement", summary="The resultaträkning, with how far its figures can be trusted", response_model=None)
@with_route_context("report.income_statement")
async def get_income_statement(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return refused(ctx, "REPORT_PERIOD_REQUIRED")
  period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, period_id)
  try:
    chosen = parse_report_date_range(request.query_params, period) if period else DateRange()
    dimensions = parse_dimension_filter_params(request)
  except (DateRangeError, DimensionFilterError) as error:
    return plain_error(str(error), 400)
  window = {"from_date": chosen.from_date, "to_date": chosen.to_date}
  try:
    report = await income_statement.generate_income_statement(ctx.session, ctx.company_id, period_id, **window, dimensions=dimensions)
    # Company-wide also under a dimension filter.
    status = await data_status.build_report_data_status(ctx.session, ctx.company_id, period_id=period_id, **window)
  except Exception as error:
    ctx.log.error("income statement generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    reason = get_error_message(error)
    return refused(ctx, "REPORT_GENERATION_FAILED", details={} if reason is UNDEFINED else {"reason": reason})
  if period:
    report["period"] = _effective(chosen, period)
  return JSONResponse(to_js_value({"data": report, "data_status": status}))


@router.get("/reports/income-statement/pdf", summary="The resultaträkning as a draft PDF", response_model=None)
@with_route_context("report.income_statement.pdf", require_complete_ledger=True)
async def get_income_statement_pdf(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  repository = ReportRepository(ctx.session)
  period = await repository.fiscal_period(ctx.company_id, period_id)
  company = await repository.company_settings(ctx.company_id)
  if company is None:
    return plain_error(SETTINGS_MISSING, 404)
  # An identifiable period is part of räkenskapsinformation (BFL 7 kap): no PDF that cannot be archived with its period.
  if period is None:
    return plain_error(PDF_PERIOD_UNREADABLE, 400)
  try:
    chosen = parse_report_date_range(request.query_params, period)
    dimensions = parse_dimension_filter_params(request)
  except (DateRangeError, DimensionFilterError) as error:
    return plain_error(str(error), 400)
  try:
    report = await income_statement.generate_income_statement(
      ctx.session, ctx.company_id, period_id, from_date=chosen.from_date, to_date=chosen.to_date, dimensions=dimensions
    )
    effective = _effective(chosen, period)
    disclosure = dimension_filter_disclosure(dimensions)
    pdf = await financial_statement_pdf.render_financial_statement_pdf(
      # The partial view is disclosed in the title (BFNAR 2013:2).
      title=f"Resultaträkning: {disclosure}" if disclosure else "Resultaträkning",
      **financial_statement_pdf.build_income_statement_pdf_model(report),
      period=effective,
      company=company,
    )
    # "-utkast" keeps the draft status visible once the file leaves the browser.
    filename = f"resultatrakning{dimension_filter_file_suffix(dimensions)}-{effective['start']}--{effective['end']}-utkast.pdf"
    return file_response(pdf, filename=filename, content_type="application/pdf")
  except Exception as error:
    return user_error(error)


@router.get("/reports/income-statement/xlsx", summary="The resultaträkning as xlsx", response_model=None)
@with_route_context("report.income_statement.xlsx", require_complete_ledger=True)
async def get_income_statement_xlsx(request: Request, ctx: RouteContext) -> Response:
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
    dimensions = parse_dimension_filter_params(request)
  except (DateRangeError, DimensionFilterError) as error:
    return plain_error(str(error), 400)
  try:
    report = await income_statement.generate_income_statement(
      ctx.session, ctx.company_id, period_id, from_date=chosen.from_date, to_date=chosen.to_date, dimensions=dimensions
    )
    disclosure = dimension_filter_disclosure(dimensions)

    def sheet(name: str, rows: list[list[Any]]) -> dict[str, Any]:
      # On every sheet: a tab opened alone must still say the export is filtered (BFNAR 2013:2).
      noted = [[disclosure, "", "", None], *rows] if disclosure else rows
      columns = [text_column("Sektion"), text_column("Konto"), text_column("Kontonamn"), currency_column("Belopp")]
      return {"name": name, "columns": columns, "rows": noted, "map_row": lambda row: row}

    def group_sheet(name: str, group: Mapping[str, Any]) -> dict[str, Any]:
      rows: list[list[Any]] = []
      for section in group["sections"]:
        rows += [[section["title"], r["account_number"], r["account_name"], r["amount"]] for r in section["rows"]]
        rows.append([section["title"], "", f"Summa {section['title']}", section["subtotal"]])
      return sheet(name, [*rows, [group["heading"], "", group["total_label"], group["total"]]])

    # The PDF's groups and summary: 88 and 89 are no finansiella poster, so each class-8 block has a sheet of its own.
    model = financial_statement_pdf.build_income_statement_pdf_model(report)
    revenue, expenses, *class8 = model["groups"]
    workbook = await report_to_workbook(
      [
        group_sheet("Intäkter", revenue),
        group_sheet("Kostnader", expenses),
        *(group_sheet(group["heading"], group) for group in class8),
        sheet("Sammanfattning", [["Sammanfattning", "", line["label"], line["amount"]] for line in model["summary"]]),
      ]
    )
    filename = xlsx_filename(f"resultatrakning{dimension_filter_file_suffix(dimensions)}", company_name, _effective(chosen, period)["end"])
    return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)
  except Exception as error:
    return user_error(error)


@router.get("/reports/resultatrapport", summary="The resultatrapport: every result account beside last year or a budget", response_model=None)
@with_route_context("report.resultatrapport")
async def get_resultatrapport(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  period = await ReportRepository(ctx.session).readable_fiscal_period(ctx.company_id, period_id)
  # Another company's period_id (a page still on the previous company's year after a switch) is a stale request, not a failure.
  if period is None:
    return refused(ctx, "PERIOD_NOT_FOUND")
  try:
    chosen = parse_report_date_range(request.query_params, period)
    dimensions = parse_dimension_filter_params(request)
    budget_id = parse_budget_param(request)
  except (DateRangeError, DimensionFilterError, BudgetParamError) as error:
    return plain_error(str(error), 400)
  try:
    return data_response(await _resultatrapport(ctx, period_id, chosen, dimensions, budget_id))
  except ReportBudgetError as error:
    return refused(ctx, error.code)
  except Exception as error:
    ctx.log.error("resultatrapport generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return user_error(error)


@router.get("/reports/resultatrapport/pdf", summary="The resultatrapport as PDF", response_model=None)
@with_route_context("report.resultatrapport.pdf", require_complete_ledger=True)
async def get_resultatrapport_pdf(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  repository = ReportRepository(ctx.session)
  period = await repository.fiscal_period(ctx.company_id, period_id)
  company = await repository.company_settings(ctx.company_id)
  if company is None:
    return plain_error(SETTINGS_MISSING, 404)
  if period is None:
    return plain_error(PDF_PERIOD_UNREADABLE, 400)
  try:
    chosen = parse_report_date_range(request.query_params, period)
    dimensions = parse_dimension_filter_params(request)
    budget_id = parse_budget_param(request)
  except (DateRangeError, DimensionFilterError, BudgetParamError) as error:
    return plain_error(str(error), 400)
  try:
    report = await _resultatrapport(ctx, period_id, chosen, dimensions, budget_id)
    pdf = await operational_report_pdf.render_resultatrapport_pdf(report, company, filter_note=dimension_filter_disclosure(dimensions))
    filename = f"resultatrapport{dimension_filter_file_suffix(dimensions)}-{report['period']['start']}--{report['period']['end']}.pdf"
    return file_response(pdf, filename=filename, content_type="application/pdf")
  except ReportBudgetError as error:
    return refused(ctx, error.code)
  except Exception as error:
    return user_error(error)


@router.get("/reports/resultatrapport/xlsx", summary="The resultatrapport as xlsx", response_model=None)
@with_route_context("report.resultatrapport.xlsx", require_complete_ledger=True)
async def get_resultatrapport_xlsx(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  try:
    budget_id = parse_budget_param(request)
  except BudgetParamError as error:
    return plain_error(str(error), 400)
  repository = ReportRepository(ctx.session)
  company_name = await repository.company_name(ctx.company_id)
  period = await repository.readable_fiscal_period(ctx.company_id, period_id)
  if period is None:
    return refused(ctx, "PERIOD_NOT_FOUND")
  try:
    chosen = parse_report_date_range(request.query_params, period)
    dimensions = parse_dimension_filter_params(request)
  except (DateRangeError, DimensionFilterError) as error:
    return plain_error(str(error), 400)
  try:
    report = await _resultatrapport(ctx, period_id, chosen, dimensions, budget_id)
    with_budget = (report.get("budget") or {}).get("applied") is True
    # What the figures leave out goes on top: a filtered export must never pass for the whole report (BFNAR 2013:2).
    vouchers = format_latest_vouchers(report.get("latest_vouchers"))
    notes = (dimension_filter_disclosure(dimensions), f"{LATEST_VOUCHERS_LABEL}: {vouchers}" if vouchers else None, budget_disclosure(report.get("budget")))
    rows = [*(_xlsx_row(note, None, "", None, None, None, with_budget) for note in notes if note), *_resultatrapport_rows(report, with_budget)]
    budget_columns = [currency_column("Budget"), currency_column("Avvikelse"), percent_column("Avvikelse %")] if with_budget else []
    columns = [
      *(text_column(label) for label in ("Grupp", "Konto", "Kontonamn")),
      currency_column("Aktuell period"),
      *budget_columns,
      currency_column("Föregående period"),
    ]
    workbook = await report_to_workbook([{"name": "Resultatrapport", "columns": columns, "rows": rows, "map_row": lambda row: row}])
    filename = xlsx_filename(f"resultatrapport{dimension_filter_file_suffix(dimensions)}", company_name, report["period"]["end"])
    return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)
  except ReportBudgetError as error:
    return refused(ctx, error.code)
  except Exception as error:
    ctx.log.error("resultatrapport xlsx generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return user_error(error)


def _effective(chosen: DateRange, period: Mapping[str, str]) -> dict[str, str]:
  return {"start": chosen.from_date or period["period_start"], "end": chosen.to_date or period["period_end"]}


async def _resultatrapport(ctx: RouteContext, period_id: str, chosen: DateRange, dimensions: dict[str, str] | None, budget_id: str | None) -> dict[str, Any]:
  return await resultatrapport.generate_resultatrapport(
    ctx.session, ctx.company_id, period_id, from_date=chosen.from_date, to_date=chosen.to_date, dimensions=dimensions, budget_id=budget_id
  )


def _xlsx_row(group: str, account: str | None, name: str, current: Any, prior: Any, budget: Mapping[str, Any] | None, with_budget: bool) -> list[Any]:
  compared: list[Any] = []
  if with_budget:
    percent = budget["deviation_percent"] if budget else None
    # The column's format is a fraction (0.00%); the report answers percent.
    compared = [
      budget["budget"] if budget else None,
      budget["deviation"] if budget else None,
      None if percent is None else from_double(to_double(percent) / 100),
    ]
  return [group, account or "", name, current, *compared, prior]


def _resultatrapport_rows(report: Mapping[str, Any], with_budget: bool) -> list[list[Any]]:
  """Every account under its class; class 8 in the resultaträkning's blocks with Resultat efter finansiella poster between."""

  def block(label: str, accounts: Sequence[Mapping[str, Any]], sum_label: str, of: Mapping[str, Any]) -> list[list[Any]]:
    return [
      *(_xlsx_row(label, r["account_number"], r["account_name"], r["current_period"], r["prior_period"], r.get("budget"), with_budget) for r in accounts),
      _xlsx_row(label, None, sum_label, of["subtotal_current"], of["subtotal_prior"], of.get("subtotal_budget"), with_budget),
    ]

  rows: list[list[Any]] = []
  for group in report["groups"]:
    if not group.get("subgroups"):
      rows += block(group["class_label"], group["rows"], f"Summa {group['class_label']}", group)
      continue
    placed = [(sub["above_result_after_financial"], block(sub["label"], sub["rows"], sub["total_label"], sub)) for sub in group["subgroups"]]
    rows += [row for above, block_rows in placed if above for row in block_rows]
    if line := report.get("result_after_financial"):
      rows.append(_xlsx_row("Resultat", None, line["label"], line["current"], line["prior"], line.get("budget"), with_budget))
    rows += [row for above, block_rows in placed if not above for row in block_rows]
  result = (report["net_result_current"], report["net_result_prior"], report.get("net_result_budget"))
  return [*rows, _xlsx_row("Resultat", None, "Beräknat resultat", *result, with_budget)]
