"""The huvudbok, grundbok and lönejournal files, the lönejournal, the KPI report and its months, and the statement reconciliation
(ports of src/app/api/reports/{general-ledger/xlsx,journal-register/xlsx,salary-journal,salary-journal/xlsx,monthly-breakdown,kpi,
statement-reconciliation}/route.ts), registered on the reports router:

GET /reports/general-ledger/xlsx                       ?period_id, ?account_from, ?account_to, a date range and a dimension
GET /reports/journal-register/xlsx                     ?period_id
GET /reports/salary-journal, /reports/salary-journal/xlsx   ?year (this one by default), ?month_from, ?month_to
GET /reports/monthly-breakdown, /reports/kpi           ?period_id and a dimension
GET /reports/statement-reconciliation                  ?period_id; årets resultat from every surface
"""

import math
from collections.abc import Mapping
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.accounts.account_classifier import js_parse_int
from api.agent.service import session_failure_response
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import stockholm_year_month
from api.common.db_error import db_error
from api.common.error_messages import UNDEFINED, get_error_message
from api.common.file_response import file_response
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.reports import data_status, dimension_labels, general_ledger, journal_register, kpi_report, monthly_breakdown, salary_journal, statement_reconciliation
from api.reports.balance_endpoints import PERIOD_ID_REQUIRED
from api.reports.date_range import DateRange, DateRangeError, parse_report_date_range
from api.reports.dimension_filter import DimensionFilterError, dimension_filter_disclosure, dimension_filter_file_suffix, parse_dimension_filter_params
from api.reports.endpoints import data_response, plain_error, router, search_param, user_error
from api.reports.repository import ReportRepository
from api.reports.xlsx_export import (
  XLSX_CONTENT_TYPE,
  currency_column,
  date_column,
  integer_column,
  parse_cell_date,
  report_to_workbook,
  text_column,
  xlsx_filename,
)

__all__ = ["router"]

_CATEGORY_LABELS = {"arbetare": "Arbetare", "tjansteman": "Tjänsteman"}
_GROUP_LABELS = {"arbetare": "Arbetare", "tjansteman": "Tjänstemän", "company_owner": "Företagsledare", "board_member": "Styrelse"}
_SALARY_AMOUNTS = (
  ("grossSalary", "Bruttolön"),
  ("taxWithheld", "Skatt"),
  ("netSalary", "Nettolön"),
  ("avgifterAmount", "Arbetsgivaravgifter"),
  ("vacationAccrual", "Semesterlönereservation"),
  ("vacationAccrualAvgifter", "Semesterskuld avgifter"),
  ("totalEmployerCost", "Total arbetsgivarkostnad"),
)
_SALARY_DAYS = (("sickDays", "Sjukdagar"), ("vabDays", "VAB-dagar"), ("parentalDays", "Föräldradagar"), ("vacationDaysTaken", "Semesterdagar uttagna"))


@router.get("/reports/general-ledger/xlsx", summary="The huvudbok as xlsx", response_model=None)
@with_route_context("report.general_ledger.xlsx", require_complete_ledger=True)
async def get_general_ledger_xlsx(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  repository = ReportRepository(ctx.session)
  company_name = await repository.company_name(ctx.company_id)
  try:
    dimensions = parse_dimension_filter_params(request)
    period = await repository.fiscal_period(ctx.company_id, period_id)
    chosen = parse_report_date_range(request.query_params, period) if period else DateRange()
  except (DateRangeError, DimensionFilterError) as error:
    return plain_error(str(error), 400)
  try:
    report = await general_ledger.generate_general_ledger(
      ctx.session,
      ctx.company_id,
      period_id,
      search_param(request, "account_from") or None,
      search_param(request, "account_to") or None,
      dimensions=dimensions,
      from_date=chosen.from_date,
      to_date=chosen.to_date,
    )
    # The lines' tags go last, so the other columns keep their places, and only when some exported line has one.
    tagged = any(line.get("dimensions") for account in report["accounts"] for line in account["lines"])
    names = await dimension_labels.load_dimension_names(ctx.session, ctx.company_id) if tagged else {}
    rows = [row for account in report["accounts"] for row in _ledger_rows(account, names)]
    if disclosure := dimension_filter_disclosure(dimensions):
      # A filtered huvudbok opens each account at the object's own IB (#3313): unsaid, it would read as a full one.
      rows.insert(0, [disclosure, "", None, "", "Ingående balans avser endast objektets egna IB-rader", "", None, None, None, ""])
    columns = [
      *(text_column("Konto"), text_column("Kontonamn"), date_column("Datum"), text_column("Verifikat"), text_column("Beskrivning"), text_column("Källa")),
      *(currency_column(label) for label in ("Debet", "Kredit", "Saldo")),
      *([text_column("Dimensioner")] if tagged else []),
    ]
    workbook = await report_to_workbook([{"name": "Huvudbok", "columns": columns, "rows": rows, "map_row": lambda row: row[: len(columns)]}])
    filename = xlsx_filename(f"huvudbok{dimension_filter_file_suffix(dimensions)}", company_name, report["period"]["end"])
    return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)
  except Exception as error:
    return user_error(error)


def _ledger_rows(account: Mapping[str, Any], names: Mapping[str, str]) -> list[list[Any]]:
  """An account's opening balance, its lines with the running balance, and its closing balance."""
  head = [account["account_number"], account["account_name"]]
  return [
    [*head, None, "", "Ingående balans", "", 0, 0, account["opening_balance"], ""],
    *(
      [
        *(*head, parse_cell_date(line["date"]), format_voucher(line), line["description"], line["source_type"]),
        *(line["debit"], line["credit"], line["balance"], dimension_labels.format_line_dimensions(line.get("dimensions"), names)),
      ]
      for line in account["lines"]
    ),
    [*head, None, "", "Utgående balans", "", account["total_debit"], account["total_credit"], account["closing_balance"], ""],
  ]


@router.get("/reports/journal-register/xlsx", summary="The grundbok as xlsx", response_model=None)
@with_route_context("report.journal_register.xlsx", require_complete_ledger=True)
async def get_journal_register_xlsx(request: Request, ctx: RouteContext) -> Response:
  """One row per line, the verifikat's own columns repeated so the file can be filtered in Excel."""
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  company_name = await ReportRepository(ctx.session).company_name(ctx.company_id)
  try:
    report = await journal_register.generate_journal_register(ctx.session, ctx.company_id, period_id)
    rows = [
      [
        *(format_voucher(entry), parse_cell_date(entry["date"]), entry["description"], entry["source_type"], entry["status"]),
        *(line["account_number"], line["account_name"], line["debit"], line["credit"]),
      ]
      for entry in report["entries"]
      for line in entry["lines"]
    ]
    columns = [
      *(text_column("Verifikat"), date_column("Datum")),
      *(text_column(label) for label in ("Beskrivning", "Källa", "Status", "Konto", "Kontonamn")),
      *(currency_column("Debet"), currency_column("Kredit")),
    ]
    workbook = await report_to_workbook([{"name": "Grundbok", "columns": columns, "rows": rows, "map_row": lambda row: row}])
    filename = xlsx_filename("grundbok", company_name, report["period"]["end"])
    return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)
  except Exception as error:
    return user_error(error)


@router.get("/reports/salary-journal", summary="The lönejournal: every employee of the booked runs, per month", response_model=None)
@with_route_context("report.salary_journal")
async def get_salary_journal(request: Request, ctx: RouteContext) -> Response:
  try:
    report, _ = await _salary_journal(request, ctx)
    return data_response(report)
  except Exception as error:
    return user_error(error)


@router.get("/reports/salary-journal/xlsx", summary="The lönejournal as xlsx, with totals per category", response_model=None)
@with_route_context("report.salary_journal.xlsx", require_complete_ledger=True)
async def get_salary_journal_xlsx(request: Request, ctx: RouteContext) -> Response:
  company_name = await ReportRepository(ctx.session).company_name(ctx.company_id)
  try:
    report, month_to = await _salary_journal(request, ctx)
    amounts = [currency_column(label) for _, label in _SALARY_AMOUNTS]
    workbook = await report_to_workbook(
      [
        {
          "name": "Lönejournal",
          "columns": [
            *(text_column(label) for label in ("Anställd", "Personnr (4)", "Anställning", "Personalkategori")),
            *(integer_column("År"), integer_column("Månad"), date_column("Utbetalningsdatum")),
            *amounts,
            *(integer_column(label) for _, label in _SALARY_DAYS),
            text_column("Status"),
          ],
          "rows": report["rows"],
          "map_row": lambda r: [
            *(r["employeeName"], r["personnummerLast4"], r["employmentType"], _CATEGORY_LABELS.get(r["personnelCategory"], "")),
            *(r["periodYear"], r["periodMonth"], parse_cell_date(r["paymentDate"])),
            *(r[key] for key, _ in (*_SALARY_AMOUNTS, *_SALARY_DAYS)),
            r["salaryRunStatus"],
          ],
        },
        {
          "name": "Summa per kategori",
          "columns": [text_column("Kategori"), integer_column("Anställda"), *amounts],
          "rows": report["groupTotals"],
          "map_row": lambda g: [_GROUP_LABELS[g["group"]], g["employeeCount"], *(g[key] for key, _ in _SALARY_AMOUNTS)],
        },
      ]
    )
    # The end month's last day, near enough to order the files by.
    end_month = "12" if month_to is None else "NaN" if math.isnan(month_to) else f"{month_to:02.0f}"
    filename = xlsx_filename("lonejournal", company_name, f"{report['period']['year']}-{end_month}-31")
    return file_response(workbook, filename=filename, content_type=XLSX_CONTENT_TYPE)
  except Exception as error:
    return user_error(error)


def _month(raw: str | None) -> int | float | None:
  """parseInt of a month that was given. Text that is no number stays NaN: it limits nothing and is null in the answer."""
  if not raw:
    return None
  month = js_parse_int(raw)
  return math.nan if month is None else month


async def _salary_journal(request: Request, ctx: RouteContext) -> tuple[dict[str, Any], int | float | None]:
  """The asked for journal, and its last month when the request named one."""
  year = js_parse_int(search_param(request, "year") or str(stockholm_year_month()["year"]))
  if year is None:
    raise db_error({"message": 'invalid input syntax for type integer: "NaN"', "code": "22P02"}, None)
  month_from, month_to = (_month(search_param(request, name)) for name in ("month_from", "month_to"))
  return await salary_journal.generate_salary_journal(ctx.session, ctx.company_id, year, month_from, month_to), month_to


@router.get("/reports/monthly-breakdown", summary="Income and expenses per month of a fiscal period", response_model=None)
@with_route_context("report.monthly_breakdown")
async def get_monthly_breakdown(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  try:
    dimensions = parse_dimension_filter_params(request)
  except DimensionFilterError as error:
    return plain_error(str(error), 400)
  try:
    return data_response(await monthly_breakdown.generate_monthly_breakdown(ctx.session, ctx.company_id, period_id, dimensions=dimensions))
  except Exception:
    return plain_error("Failed to generate monthly breakdown", 500)


@router.get("/reports/kpi", summary="The nyckeltal of a fiscal period, with how current they are", response_model=None)
@with_route_context("report.kpi")
async def get_kpi(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  try:
    dimensions = parse_dimension_filter_params(request)
  except DimensionFilterError as error:
    return plain_error(str(error), 400)
  op = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)
  outcome = await kpi_report.generate_kpi_report(op, period_id, dimensions=dimensions)
  if not outcome.ok:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  # Company-wide also under a dimension filter.
  status = await data_status.build_report_data_status(ctx.session, ctx.company_id, period_id=period_id)
  return JSONResponse(to_js_value({"data": outcome.data, "data_status": status}))


@router.get("/reports/statement-reconciliation", summary="Årets resultat from every surface, with any disagreement named", response_model=None)
@with_route_context("report.statement_reconciliation")
async def get_statement_reconciliation(request: Request, ctx: RouteContext) -> Response:
  period_id = search_param(request, "period_id")
  if not period_id:
    return plain_error(PERIOD_ID_REQUIRED, 400)
  try:
    return JSONResponse(to_js_value(await statement_reconciliation.reconcile_statements(ctx.session, ctx.company_id, period_id)))
  except Exception as error:
    message = get_error_message(error, context="journal_entry")
    body = {} if message is UNDEFINED else {"error": message}
    return JSONResponse(body, status_code=404 if str(error) == statement_reconciliation.PERIOD_NOT_FOUND else 500)
