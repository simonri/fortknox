"""The leverantörsreskontra routes (ports of src/app/api/reports/supplier-ledger/{route,pdf/route,xlsx/route}.ts), registered
on the reports router:

GET /reports/supplier-ledger                               the ledger, with the 2440 reconciliation when ?period_id
GET /reports/supplier-ledger/pdf, /reports/supplier-ledger/xlsx   the same as a file
"""

from datetime import UTC, datetime
from decimal import Decimal

from fastapi import Request
from starlette.responses import Response

from api.common.dates import today_iso_stockholm
from api.common.file_response import file_response
from api.common.route_context import RouteContext, with_route_context
from api.reports import ledgers, reskontra_pdf, supplier_reconciliation, xlsx_export
from api.reports.ar_ledger import AGING_BUCKETS
from api.reports.endpoints import data_response, plain_error, router, search_param, user_error
from api.reports.ledger_as_of import ledger_as_of_refusal, parse_ledger_as_of_date
from api.reports.repository import ReportRepository

__all__ = ["router"]


@router.get("/reports/supplier-ledger", summary="The leverantörsreskontra with aging, and its reconciliation with 2440", response_model=None)
@with_route_context("report.supplier_ledger")
async def supplier_ledger(request: Request, ctx: RouteContext) -> Response:
  as_of = parse_ledger_as_of_date(search_param(request, "as_of_date"))
  if not as_of["ok"]:
    return ledger_as_of_refusal(as_of, ctx.log, ctx.request_id)
  period_id = search_param(request, "period_id")
  ledger = await ledgers.generate_supplier_ledger(ctx.session, ctx.company_id, as_of["asOfDate"])
  reconciliation = await supplier_reconciliation.generate_supplier_reconciliation(ctx.session, ctx.company_id, period_id) if period_id else None
  return data_response({"ledger": ledger, "reconciliation": reconciliation})


@router.get("/reports/supplier-ledger/pdf", summary="The leverantörsreskontra as PDF", response_model=None)
@with_route_context("report.supplier_ledger.pdf", require_complete_ledger=True)
async def supplier_ledger_pdf(request: Request, ctx: RouteContext) -> Response:
  as_of = parse_ledger_as_of_date(search_param(request, "as_of_date"))
  if not as_of["ok"]:
    return ledger_as_of_refusal(as_of, ctx.log, ctx.request_id)
  as_of_date = as_of["asOfDate"] or today_iso_stockholm()
  company = await ReportRepository(ctx.session).company_settings(ctx.company_id)
  if company is None:
    return plain_error("Företagsinställningar saknas", 404)
  try:
    ledger = await ledgers.generate_supplier_ledger(ctx.session, ctx.company_id, as_of_date)
    pdf = await reskontra_pdf.render_reskontra_pdf(
      title="Leverantörsreskontra",
      counterparty_label="Leverantör",
      as_of_date=as_of_date,
      aging=[{**entry, "name": entry["supplier_name"]} for entry in ledger["entries"]],
      totals={
        **{bucket: sum((e[bucket] for e in ledger["entries"]), Decimal(0)) for bucket in AGING_BUCKETS},
        "current": ledger["total_current"],
        "total_outstanding": ledger["total_outstanding"],
      },
      unpaid_count=ledger["unpaid_count"],
      unconverted_fx_count=ledger["unconverted_fx_count"],
      company=company,
      generated_at=datetime.now(UTC).isoformat(),
    )
    filename = xlsx_export.export_filename("leverantorsreskontra", company["company_name"], as_of_date, "pdf")
    return file_response(pdf, filename=filename, content_type="application/pdf")
  except Exception as error:
    return user_error(error)


@router.get("/reports/supplier-ledger/xlsx", summary="The leverantörsreskontra as xlsx", response_model=None)
@with_route_context("report.supplier_ledger.xlsx", require_complete_ledger=True)
async def supplier_ledger_xlsx(request: Request, ctx: RouteContext) -> Response:
  as_of = parse_ledger_as_of_date(search_param(request, "as_of_date"))
  if not as_of["ok"]:
    return ledger_as_of_refusal(as_of, ctx.log, ctx.request_id)
  company_name = await ReportRepository(ctx.session).company_name(ctx.company_id)
  try:
    ledger = await ledgers.generate_supplier_ledger(ctx.session, ctx.company_id, as_of["asOfDate"])
    aging = ("Ej förfallet", "1-30 dagar", "31-60 dagar", "61-90 dagar", "90+ dagar", "Totalt utestående")
    workbook = await xlsx_export.report_to_workbook(
      [
        {
          "name": "Leverantörsreskontra",
          "columns": [xlsx_export.text_column("Leverantör"), *(xlsx_export.currency_column(label) for label in aging)],
          "rows": ledger["entries"],
          "map_row": lambda e: [e["supplier_name"], *(e[bucket] for bucket in AGING_BUCKETS), e["total_outstanding"]],
        }
      ]
    )
    filename = xlsx_export.xlsx_filename("leverantorsreskontra", company_name, as_of["asOfDate"] or today_iso_stockholm())
    return file_response(workbook, filename=filename, content_type=xlsx_export.XLSX_CONTENT_TYPE)
  except Exception as error:
    return user_error(error)
