"""The kundreskontra routes (ports of src/app/api/reports/ar-ledger/**), registered on the reports router:

GET /reports/ar-ledger                                   the ledger, with the 1510 reconciliation when ?period_id
GET /reports/ar-ledger/pdf, /reports/ar-ledger/xlsx      the same as a file
GET /reports/ar-ledger/customer/{customer_id}/invoices   the invoices behind a customer's balance
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.common.dates import today_iso_stockholm
from api.common.file_response import file_response
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.money import round_ore
from api.reports import ar_ledger_invoices, ar_reconciliation, ledgers, reskontra_pdf, xlsx_export
from api.reports.ar_ledger import AGING_BUCKETS, customer_receivables, decimal_of, is_settled_row, outstanding_in_sek
from api.reports.endpoints import data_response, plain_error, router, search_param, user_error
from api.reports.ledger_as_of import ledger_as_of_refusal, parse_ledger_as_of_date
from api.reports.repository import ReportRepository

__all__ = ["router"]


@router.get("/reports/ar-ledger", summary="The kundreskontra with aging, and its reconciliation with 1510", response_model=None)
@with_route_context("report.ar_ledger")
async def ar_ledger(request: Request, ctx: RouteContext) -> Response:
  as_of = parse_ledger_as_of_date(search_param(request, "as_of_date"))
  if not as_of["ok"]:
    return ledger_as_of_refusal(as_of, ctx.log, ctx.request_id)
  period_id = search_param(request, "period_id")
  ledger = await ledgers.generate_ar_ledger(ctx.session, ctx.company_id, as_of["asOfDate"])
  reconciliation = await ar_reconciliation.generate_ar_reconciliation(ctx.session, ctx.company_id, period_id) if period_id else None
  return data_response({"ledger": ledger, "reconciliation": reconciliation})


@router.get("/reports/ar-ledger/pdf", summary="The kundreskontra as PDF", response_model=None)
@with_route_context("report.ar_ledger.pdf", require_complete_ledger=True)
async def ar_ledger_pdf(request: Request, ctx: RouteContext) -> Response:
  as_of = parse_ledger_as_of_date(search_param(request, "as_of_date"))
  if not as_of["ok"]:
    return ledger_as_of_refusal(as_of, ctx.log, ctx.request_id)
  as_of_date = as_of["asOfDate"] or today_iso_stockholm()
  company = await ReportRepository(ctx.session).company_settings(ctx.company_id)
  if company is None:
    return plain_error("Företagsinställningar saknas", 404)
  try:
    ledger = await ledgers.generate_ar_ledger(ctx.session, ctx.company_id, as_of_date)
    entries = ledger["entries"]
    pdf = await reskontra_pdf.render_reskontra_pdf(
      title="Kundreskontra",
      counterparty_label="Kund",
      as_of_date=as_of_date,
      aging=[{**entry, "name": entry["customer_name"]} for entry in entries],
      totals={
        **{bucket: sum((e[bucket] for e in entries), Decimal(0)) for bucket in AGING_BUCKETS},
        "current": ledger["total_current"],
        "total_outstanding": ledger["total_outstanding"],
      },
      unpaid_count=ledger["unpaid_count"],
      unconverted_fx_count=ledger["unconverted_fx_count"],
      invoices=[{**inv, "counterparty": entry["customer_name"]} for entry in entries for inv in entry["invoices"] if inv["outstanding"] != 0],
      company=company,
      generated_at=datetime.now(UTC).isoformat(),
    )
    filename = xlsx_export.export_filename("kundreskontra", company["company_name"], as_of_date, "pdf")
    return file_response(pdf, filename=filename, content_type="application/pdf")
  except Exception as error:
    return user_error(error)


@router.get("/reports/ar-ledger/xlsx", summary="The kundreskontra as xlsx", response_model=None)
@with_route_context("report.ar_ledger.xlsx", require_complete_ledger=True)
async def ar_ledger_xlsx(request: Request, ctx: RouteContext) -> Response:
  as_of = parse_ledger_as_of_date(search_param(request, "as_of_date"))
  if not as_of["ok"]:
    return ledger_as_of_refusal(as_of, ctx.log, ctx.request_id)
  company_name = await ReportRepository(ctx.session).company_name(ctx.company_id)
  try:
    ledger = await ledgers.generate_ar_ledger(ctx.session, ctx.company_id, as_of["asOfDate"])
    text, currency, decimal, day = xlsx_export.text_column, xlsx_export.currency_column, xlsx_export.decimal_column, xlsx_export.date_column
    aging = ("Ej förfallet", "1-30 dagar", "31-60 dagar", "61-90 dagar", "90+ dagar", "Totalt utestående")
    workbook = await xlsx_export.report_to_workbook(
      [
        {
          "name": "Åldersfördelning",
          "columns": [text("Kund"), *(currency(label) for label in aging)],
          "rows": ledger["entries"],
          "map_row": lambda e: [e["customer_name"], *(e[bucket] for bucket in AGING_BUCKETS), e["total_outstanding"]],
        },
        {
          "name": "Fakturor",
          # Totalt/Betalt/Utestående are in the invoice's own currency (Valuta): the kr format fits only the SEK column.
          "columns": [
            *(text("Kund"), text("Fakturanr"), day("Fakturadatum"), day("Förfallodatum"), decimal("Totalt"), decimal("Betalt")),
            *(decimal("Utestående"), currency("Utestående (SEK)"), xlsx_export.integer_column("Dagar förfallet"), text("Valuta")),
          ],
          "rows": [{**inv, "customer_name": e["customer_name"]} for e in ledger["entries"] for inv in e["invoices"]],
          "map_row": lambda r: [
            r["customer_name"],
            r["invoice_number"],
            xlsx_export.parse_cell_date(r["invoice_date"]),
            xlsx_export.parse_cell_date(r["due_date"]),
            *(r[key] for key in ("total", "paid_amount", "outstanding", "outstanding_sek", "days_overdue", "currency")),
          ],
        },
      ]
    )
    filename = xlsx_export.xlsx_filename("kundreskontra", company_name, as_of["asOfDate"] or today_iso_stockholm())
    return file_response(workbook, filename=filename, content_type=xlsx_export.XLSX_CONTENT_TYPE)
  except Exception as error:
    return user_error(error)


@router.get("/reports/ar-ledger/customer/{customer_id}/invoices", summary="The invoices behind a customer's outstanding balance", response_model=None)
@with_route_context("report.ar_ledger.customer_invoices")
async def ar_ledger_customer_invoices(ctx: RouteContext, customer_id: str) -> Response:
  """The live kundreskontra population of the customer as ReportSourceLines. `journal_entry_id` is the registration
  verifikat (the invoice engine's own entry, else the one the invoice is linked to, crm#1094), empty without one. Every open
  invoice is listed, so `next_cursor` is always null."""
  customer = await ReportRepository(ctx.session).customer(ctx.company_id, customer_id) if is_uuid(customer_id) else None
  if customer is None:
    return plain_error("Kund saknas", 404)
  try:
    population = await ar_ledger_invoices.fetch_ar_ledger_invoices(ctx.session, ctx.company_id, customer_id=customer_id)
  except Exception as error:
    return user_error(error)
  population.sort(key=lambda inv: inv["invoice_date"])
  pairs = await customer_receivables(ctx.session, ctx.company_id, population)

  def line(inv: dict[str, Any]) -> dict[str, Any]:
    entry = inv["voucher"] or {}
    outstanding = pairs.outstanding[inv["id"]]
    outstanding_sek = outstanding_in_sek(outstanding, inv)
    description = entry.get("description")
    return {
      "journal_entry_id": entry.get("id", ""),
      "voucher_number": entry.get("voucher_number", 0),
      "voucher_series": entry.get("voucher_series") or "A",
      "date": inv["invoice_date"] or "",
      "description": f"Faktura {inv['invoice_number'] or '(utkast)'}" if description is None else description,
      "debit": outstanding if outstanding_sek is None else outstanding_sek,
      "credit": 0,
      "invoice_id": inv["id"],
      "invoice_number": inv["invoice_number"],
      "outstanding": outstanding,
      "outstanding_sek": outstanding_sek,
      "currency": inv["currency"] or "SEK",
      "paid_amount": round_ore(decimal_of(inv["total"]) - outstanding),
      "due_date": inv["due_date"],
    }

  lines = [line(inv) for inv in population if not is_settled_row(inv, pairs)]
  return data_response({"customer_id": customer["id"], "customer_name": customer["name"], "lines": lines, "next_cursor": None})
