"""The balansräkning and balansrapport routes (ports of src/app/api/reports/balance-sheet/** and balansrapport/**), registered on
the reports router:

GET /reports/balance-sheet, /reports/balance-sheet/pdf, /reports/balance-sheet/xlsx    in uppställningsform
GET /reports/balansrapport, /reports/balansrapport/pdf, /reports/balansrapport/xlsx    every account, IB to UB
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
from api.reports import balance_sheet, balansrapport, data_status, financial_statement_pdf, operational_report_pdf
from api.reports.date_range import DateRange, DateRangeError, parse_report_date_range
from api.reports.endpoints import data_response, plain_error, refused, router, search_param, user_error
from api.reports.latest_vouchers import LATEST_VOUCHERS_LABEL, format_latest_vouchers
from api.reports.repository import ReportRepository
from api.reports.xlsx_export import XLSX_CONTENT_TYPE, currency_column, report_to_workbook, text_column, xlsx_filename

__all__ = ["router"]

PERIOD_ID_REQUIRED = "period_id is required"
PERIOD_UNREADABLE = "Räkenskapsperioden kunde inte läsas."
PDF_PERIOD_UNREADABLE = f"{PERIOD_UNREADABLE} Välj en befintlig period innan du genererar PDF."
SETTINGS_MISSING = "Företagsinställningar saknas"


@router.get("/reports/balance-sheet", summary="The balansräkning, with how far its figures can be trusted", response_model=None)
@with_route_context("report.balance_sheet")
async def get_balance_sheet(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return refused(ctx, "REPORT_PERIOD_REQUIRED")
  period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, period_id)
  chosen = DateRange()
  if period:
    try:
      chosen = parse_report_date_range(request.query_params, period)
    except DateRangeError as error:
      return plain_error(str(error), 400)
  try:
    report = await balance_sheet.generate_balance_sheet(ctx.session, ctx.company_id, period_id, from_date=chosen.from_date, to_date=chosen.to_date)
    # The balances at to_date carry every row from the period start, so the status covers the period start to to_date.
    status = await data_status.build_report_data_status(ctx.session, ctx.company_id, period_id=period_id, to_date=chosen.to_date)
  except Exception as error:
    ctx.log.error("balance sheet generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    reason = get_error_message(error)
    return refused(ctx, "REPORT_GENERATION_FAILED", details={} if reason is UNDEFINED else {"reason": reason})
  if period:
    report["period"] = _effective(chosen, period)
  return JSONResponse(to_js_value({"data": report, "data_status": status}))


@router.get("/reports/balance-sheet/pdf", summary="The balansräkning as a draft PDF", response_model=None)
@with_route_context("report.balance_sheet.pdf", require_complete_ledger=True)
async def get_balance_sheet_pdf(request: Request, ctx: RouteContext) -> Response:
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
  except DateRangeError as error:
    return plain_error(str(error), 400)
  try:
    report = await balance_sheet.generate_balance_sheet(ctx.session, ctx.company_id, period_id, from_date=chosen.from_date, to_date=chosen.to_date)
    report["period"] = _effective(chosen, period)
    if financial_statement_pdf.balance_sheet_imbalance_kronor(report) >= 1:
      return plain_error("Balansräkningen balanserar inte (tillgångar ≠ eget kapital och skulder). Åtgärda differensen innan du genererar PDF.", 400)
    pdf = await financial_statement_pdf.render_financial_statement_pdf(
      title="Balansräkning",
      groups=financial_statement_pdf.build_balance_sheet_pdf_model(report)["groups"],
      period=report["period"],
      company=company,
    )
    # "-utkast" keeps the draft status visible once the file leaves the browser, beside the ÅRL 2:7 disclaimer in it.
    filename = f"balansrakning-{report['period']['start']}--{report['period']['end']}-utkast.pdf"
    return file_response(pdf, filename=filename, content_type="application/pdf")
  except Exception as error:
    return user_error(error)


@router.get("/reports/balance-sheet/xlsx", summary="The balansräkning as xlsx", response_model=None)
@with_route_context("report.balance_sheet.xlsx", require_complete_ledger=True)
async def get_balance_sheet_xlsx(request: Request, ctx: RouteContext) -> Response:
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
    report = await balance_sheet.generate_balance_sheet(ctx.session, ctx.company_id, period_id, from_date=chosen.from_date, to_date=chosen.to_date)

    def sheet(heading: str, sections: Sequence[Mapping[str, Any]], total: Any) -> dict[str, Any]:
      """Each section's rows and its subtotal, then the grand total, as the PDF lays them out."""
      rows: list[list[Any]] = []
      for section in sections:
        rows += [[section["title"], r["account_number"], r["account_name"], r["amount"]] for r in section["rows"]]
        rows.append([section["title"], "", f"Summa {section['title']}", section["subtotal"]])
      rows.append([heading, "", f"Summa {heading[0].lower()}{heading[1:]}", total])
      columns = [text_column("Sektion"), text_column("Konto"), text_column("Kontonamn"), currency_column("Belopp")]
      return {"name": heading, "columns": columns, "rows": rows, "map_row": lambda row: row}

    workbook = await report_to_workbook(
      [
        sheet("Tillgångar", report["asset_sections"], report["total_assets"]),
        sheet("Eget kapital och skulder", report["equity_liability_sections"], report["total_equity_liabilities"]),
      ]
    )
    filename = xlsx_filename("balansrakning", company_name, chosen.to_date or period["period_end"])
    return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)
  except Exception as error:
    return user_error(error)


@router.get("/reports/balansrapport", summary="The balansrapport: every balance account from IB to UB", response_model=None)
@with_route_context("report.balansrapport")
async def get_balansrapport(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  period = await ReportRepository(ctx.session).readable_fiscal_period(ctx.company_id, period_id)
  # A period_id that is not the active company's (a page still holding the previous company's year right after a company switch)
  # is a stale request, not a failure: nothing is generated from another company's period.
  if period is None:
    return refused(ctx, "PERIOD_NOT_FOUND")
  try:
    chosen = parse_report_date_range(request.query_params, period)
  except DateRangeError as error:
    return plain_error(str(error), 400)
  try:
    report = await balansrapport.generate_balansrapport(ctx.session, ctx.company_id, period_id, from_date=chosen.from_date, to_date=chosen.to_date)
    return data_response(report)
  except Exception as error:
    ctx.log.error("balansrapport generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return user_error(error)


@router.get("/reports/balansrapport/pdf", summary="The balansrapport as PDF", response_model=None)
@with_route_context("report.balansrapport.pdf", require_complete_ledger=True)
async def get_balansrapport_pdf(request: Request, ctx: RouteContext) -> Response:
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
  except DateRangeError as error:
    return plain_error(str(error), 400)
  try:
    report = await balansrapport.generate_balansrapport(ctx.session, ctx.company_id, period_id, from_date=chosen.from_date, to_date=chosen.to_date)
    pdf = await operational_report_pdf.render_balansrapport_pdf(report, company)
    filename = f"balansrapport-{report['period']['start']}--{report['period']['end']}.pdf"
    return file_response(pdf, filename=filename, content_type="application/pdf")
  except Exception as error:
    return user_error(error)


@router.get("/reports/balansrapport/xlsx", summary="The balansrapport as xlsx", response_model=None)
@with_route_context("report.balansrapport.xlsx", require_complete_ledger=True)
async def get_balansrapport_xlsx(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  repository = ReportRepository(ctx.session)
  company_name = await repository.company_name(ctx.company_id)
  period = await repository.readable_fiscal_period(ctx.company_id, period_id)
  if period is None:
    return refused(ctx, "PERIOD_NOT_FOUND")
  try:
    chosen = parse_report_date_range(request.query_params, period)
  except DateRangeError as error:
    return plain_error(str(error), 400)
  try:
    report = await balansrapport.generate_balansrapport(ctx.session, ctx.company_id, period_id, from_date=chosen.from_date, to_date=chosen.to_date)
    amounts = ("Ingående balans", "Ingående saldo", "Förändring", "Utgående balans")
    workbook = await report_to_workbook(
      [
        {
          "name": "Balansrapport",
          "columns": [*(text_column(label) for label in ("Grupp", "Avsnitt", "Konto", "Kontonamn")), *(currency_column(label) for label in amounts)],
          "rows": _balansrapport_rows(report),
          "map_row": lambda row: row,
        }
      ]
    )
    filename = xlsx_filename("balansrapport", company_name, report["period"]["end"])
    return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)
  except Exception as error:
    ctx.log.error("balansrapport xlsx generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return user_error(error)


def _effective(chosen: DateRange, period: Mapping[str, str]) -> dict[str, str]:
  return {"start": chosen.from_date or period["period_start"], "end": chosen.to_date or period["period_end"]}


def _balansrapport_rows(report: Mapping[str, Any]) -> list[list[Any]]:
  """Every account under its ÅRL heading; a heading's Summa row carries the heading too, so a filter keeps the pair."""

  def subtotals(node: Mapping[str, Any]) -> list[Any]:
    return [node[f"subtotal_{key}"] for key in ("year_ib", "ib", "change", "ub")]

  def section_rows(group: str, section: Mapping[str, Any]) -> list[list[Any]]:
    return [
      *(row for child in section["sections"] for row in section_rows(group, child)),
      *([group, section["label"], r["account_number"], r["account_name"], r["year_ib"], r["ib"], r["period_change"], r["ub"]] for r in section["rows"]),
      [group, section["label"], "", section["total_label"], *subtotals(section)],
    ]

  rows: list[list[Any]] = []
  # The latest vouchers ride as a first body row: a workbook has no preamble.
  if vouchers := format_latest_vouchers(report.get("latest_vouchers")):
    rows.append([f"{LATEST_VOUCHERS_LABEL}: {vouchers}", "", "", "", None, None, None, None])
  for group in report["groups"]:
    label = group["class_label"]
    rows += [row for section in group["sections"] for row in section_rows(label, section)]
    rows.append([label, "", "", f"Summa {label}", *subtotals(group)])
  result = report["beraknat_resultat"]
  rows.append(["Beräknat resultat", "", "", "Beräknat resultat", 0, 0, result, result])
  # The rows add up only with it. The differens is no movement, so its other columns stay blank.
  if report["differens"] != 0:
    rows.append(["Differens", "", "", "Differens (balanserar ej)", None, None, None, report["differens"]])
  return rows
