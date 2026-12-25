"""The PDFs of the operational reports (port of src/lib/reports/operational-report-pdf-template.tsx): the balansrapport. The
resultatrapport's come with their routes."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from api.common.pdf.number_text import format_date_sv, pdf_amount
from api.common.pdf.render import render_pdf
from api.reports.financial_statement_pdf import period_label
from api.reports.latest_vouchers import LATEST_VOUCHERS_LABEL, format_latest_vouchers
from api.reports.reskontra_pdf import TEMPLATES_DIR, company_header


def balansrapport_pdf_context(report: Mapping[str, Any], company: Mapping[str, Any]) -> dict[str, Any]:
  def subtotals(node: Mapping[str, Any]) -> list[str]:
    return [pdf_amount(node[f"subtotal_{key}"]) for key in ("year_ib", "ib", "change", "ub")]

  def section(node: Mapping[str, Any]) -> dict[str, Any]:
    return {
      "label": node["label"],
      "note": node.get("note"),
      "total_label": node["total_label"],
      "sections": [section(child) for child in node["sections"]],
      "rows": [
        {
          "account_number": row["account_number"],
          "account_name": row["account_name"],
          "amounts": [pdf_amount(row[key]) for key in ("year_ib", "ib", "period_change", "ub")],
        }
        for row in node["rows"]
      ],
      "subtotals": subtotals(node),
    }

  summary = [
    ("Summa tillgångar", report["total_assets_ub"]),
    ("Summa eget kapital, reserver, avsättningar och skulder", report["total_equity_liabilities_ub"]),
    ("Beräknat resultat (ej bokslutsjusterat)", report["beraknat_resultat"]),
  ]
  if report["differens"] != 0:
    summary.append(("Differens", report["differens"]))
  vouchers = format_latest_vouchers(report.get("latest_vouchers"))
  diagnosis = report.get("imbalance_diagnosis")
  return {
    "title": "Balansrapport",
    "company": company_header(company),
    "period": period_label(report["period"]),
    "latest_vouchers": f"{LATEST_VOUCHERS_LABEL}: {vouchers}" if vouchers else None,
    "groups": [{"label": g["class_label"], "sections": [section(s) for s in g["sections"]], "subtotals": subtotals(g)} for g in report["groups"]],
    "summary": [(label, pdf_amount(amount)) for label, amount in summary],
    "is_balanced": report["is_balanced"],
    "diagnosis": diagnosis["message"] if diagnosis and not report["is_balanced"] else None,
    "generated": format_date_sv(datetime.now(UTC).isoformat()),
  }


async def render_balansrapport_pdf(report: Mapping[str, Any], company: Mapping[str, Any]) -> bytes:
  return await render_pdf("reports/balansrapport.html", balansrapport_pdf_context(report, company), [TEMPLATES_DIR])
