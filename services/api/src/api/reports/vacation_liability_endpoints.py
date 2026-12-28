"""The semesterskuld (port of src/app/api/reports/vacation-liability/route.ts), registered on the reports router:

GET /reports/vacation-liability     ?as_of, ?period_id or ?year, &format=json|pdf|xlsx
"""

from collections.abc import Mapping
from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.common.api_schemas.periods import VacationLiabilityQuerySchema
from api.common.dates import stockholm_year_month, today_iso_stockholm
from api.common.file_response import file_response
from api.common.http import private_no_store
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import OMIT
from api.money import round_ore_double
from api.reports import vacation_liability
from api.reports.endpoints import data_response, refused, router, search_param
from api.reports.repository import ReportRepository
from api.reports.semesterskuld_pdf import render_semesterskuld_pdf
from api.reports.xlsx_export import XLSX_CONTENT_TYPE, currency_column, decimal_column, export_filename, report_to_workbook, text_column
from api.salary import semesterberedning

__all__ = ["router"]


@router.get("/reports/vacation-liability", summary="Semesterlöneskuld per employee (2920 and 2940) as of a date", response_model=None)
@with_route_context("report.vacation_liability", require_complete_ledger=lambda request: search_param(request, "format") in ("pdf", "xlsx"))
async def get_vacation_liability(request: Request, ctx: RouteContext) -> Response:
  """As of `as_of`, else the end of the räkenskapsår `period_id` (today while it runs), else December 31 of `year` (default the
  current one). `check` is the booked 2920/2940 against the specification and the computed liability, null when no räkenskapsår
  covers the date."""
  try:
    query = validate_query(request.query_params, VacationLiabilityQuerySchema, operation="report.vacation_liability", log=ctx.log)
  except ValidationFailed as failed:
    return failed.response
  repository = ReportRepository(ctx.session)
  if query.as_of is not OMIT:
    as_of = query.as_of
  elif query.period_id is OMIT:
    as_of = f"{stockholm_year_month()['year'] if query.year is OMIT else query.year}-12-31"
  else:
    period = await repository.fiscal_period(ctx.company_id, query.period_id)
    if period is None:
      return refused(ctx, "FISCAL_PERIOD_NOT_FOUND")
    # A year still running is valued as of today: a future date would count days not earned yet against runs not booked yet.
    as_of = min(period["period_end"], today_iso_stockholm())
  try:
    report = await vacation_liability.generate_vacation_liability(ctx.session, ctx.company_id, as_of)
    check = await _check(ctx, report, as_of)
    if query.format == "json":
      return private_no_store(data_response({**report, "check": check}))
    row = await repository.company(ctx.company_id) or {}
    company = {"name": row.get("name") or "", "org_number": row.get("org_number")}
    if query.format == "pdf":
      body, content_type = await render_semesterskuld_pdf(report=report, check=check, company=company), "application/pdf"
    else:
      body, content_type = await _workbook(report), XLSX_CONTENT_TYPE
    filename = export_filename("semesterskuld", company["name"], as_of, query.format)
    return private_no_store(file_response(body, filename=filename, content_type=content_type))
  except Exception as error:
    ctx.log.error("vacation liability generation failed", error=str(error), asOfDate=as_of)  # noqa: TRY400 - log.error, as the TS logged it
    return refused(ctx, "REPORT_GENERATION_FAILED")


async def _check(ctx: RouteContext, report: Mapping[str, Any], as_of: str) -> dict[str, float] | None:
  """A convenience beside the report: a failed ledger read drops it rather than failing the report."""
  try:
    async with ctx.session.begin_nested():
      booked = await semesterberedning.booked_vacation_balances(ctx.session, ctx.company_id, as_of)
  except Exception as error:
    ctx.log.warning("vacation liability check failed", asOfDate=as_of, error=str(error))
    return None
  return vacation_liability.vacation_liability_check(report, booked["data"]) if booked["ok"] else None


async def _workbook(report: Mapping[str, Any]) -> bytes:
  columns = [
    (text_column("Anställd"), "employeeName"),
    (text_column("Personnr (4)"), "personnummerLast4"),
    (text_column("Semesterregel"), "vacationRule"),
    (decimal_column("Dagar"), "vacationDaysEntitled"),
    (decimal_column("Uttagna dagar"), "vacationDaysTaken"),
    (decimal_column("Kvarvarande dagar"), "vacationDaysRemaining"),
    (decimal_column("Sparade dagar"), "vacationDaysSaved"),
    (currency_column("Semesterlön (2920)"), "accruedAmount"),
    (currency_column("Sociala avgifter (2940)"), "accruedAvgifter"),
    (currency_column("Summa skuld"), "totalLiability"),
    (currency_column("Förskottsskuld"), "advanceVacationDebt"),
    (decimal_column("Skuldens dagar"), "liabilityDays"),
    (currency_column("Dagvärde"), "dayValue"),
    (currency_column("Beräknad semesterlön"), "computedLiability"),
    (currency_column("Beräknade sociala avgifter"), "computedAvgifter"),
  ]
  return await report_to_workbook(
    [
      {
        "name": "Semesterskuld",
        "columns": [*(column for column, _ in columns), currency_column("Beräknad skuld")],
        "rows": report["rows"],
        "map_row": lambda row: [*(row[key] for _, key in columns), round_ore_double(row["computedLiability"] + row["computedAvgifter"])],
      }
    ]
  )
