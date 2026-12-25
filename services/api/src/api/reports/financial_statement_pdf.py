"""The uppställningsform PDF of balansräkning (port of src/lib/reports/financial-statement-pdf.ts and
financial-statement-pdf-template.tsx). The resultaträkning's half of the model comes with its route."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from api.common.pdf.number_text import format_date_sv, pdf_amount
from api.common.pdf.render import render_pdf
from api.money import js_math_round, to_double
from api.reports.reskontra_pdf import TEMPLATES_DIR, company_header


def period_label(period: Mapping[str, str]) -> str:
  return f"{format_date_sv(period['start'])}: {format_date_sv(period['end'])}" if period["start"] and period["end"] else ""


def build_balance_sheet_pdf_model(report: Mapping[str, Any]) -> dict[str, Any]:
  """buildBalanceSheetPdfModel: the groups of a balansräkning."""
  return {
    "groups": [
      {"heading": "Tillgångar", "sections": report["asset_sections"], "total_label": "Summa tillgångar", "total": report["total_assets"]},
      {
        "heading": "Eget kapital och skulder",
        "sections": report["equity_liability_sections"],
        "total_label": "Summa eget kapital och skulder",
        "total": report["total_equity_liabilities"],
      },
    ]
  }


def balance_sheet_imbalance_kronor(report: Mapping[str, Any]) -> float:
  """balanceSheetImbalanceKronor: compared in whole kronor, the SFL 22:1 convention of the statutory reports."""
  return abs(js_math_round(to_double(report["total_assets"])) - js_math_round(to_double(report["total_equity_liabilities"])))


def financial_statement_context(
  *, title: str, groups: Sequence[Mapping[str, Any]], period: Mapping[str, str], company: Mapping[str, Any], summary: Sequence[Mapping[str, Any]] = ()
) -> dict[str, Any]:
  def group_context(group: Mapping[str, Any]) -> dict[str, Any]:
    sign = -1 if group.get("negate") else 1
    return {
      "heading": group["heading"],
      "total_label": group["total_label"],
      "total": pdf_amount(sign * group["total"]),
      "sections": [
        {
          "title": section["title"],
          "rows": [{**row, "amount": pdf_amount(sign * row["amount"])} for row in section["rows"]],
          "subtotal": pdf_amount(sign * section["subtotal"]),
        }
        for section in group["sections"]
      ],
    }

  return {
    "title": title,
    "company": company_header(company),
    "period": period_label(period),
    "groups": [group_context(group) for group in groups],
    "summary": [{**row, "amount": pdf_amount(row["amount"])} for row in summary],
    "generated": format_date_sv(datetime.now(UTC).isoformat()),
  }


async def render_financial_statement_pdf(**kwargs: Any) -> bytes:
  return await render_pdf("reports/financial_statement.html", financial_statement_context(**kwargs), [TEMPLATES_DIR])
