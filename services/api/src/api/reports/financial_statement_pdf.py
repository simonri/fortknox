"""The uppställningsform PDFs of resultaträkning and balansräkning (port of src/lib/reports/financial-statement-pdf.ts and
financial-statement-pdf-template.tsx). The resultaträkning's page and Excel read the same layout."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from api.common.pdf.number_text import format_date_sv, pdf_amount
from api.common.pdf.render import render_pdf
from api.money import js_math_round, round_ore, to_double
from api.reports.class_8_groups import RESULT_AFTER_FINANCIAL_LABEL, Class8Group, split_class8
from api.reports.income_definitions import NET_RESULT_LABEL
from api.reports.reskontra_pdf import TEMPLATES_DIR, company_header


def period_label(period: Mapping[str, str]) -> str:
  return f"{format_date_sv(period['start'])}: {format_date_sv(period['end'])}" if period["start"] and period["end"] else ""


@dataclass(frozen=True, slots=True)
class Class8Block:
  group: Class8Group
  sections: list[dict[str, Any]]
  total: Decimal


@dataclass(frozen=True, slots=True)
class IncomeStatementLayout:
  operating_result: Decimal
  class8: list[Class8Block]
  # None when class 8 has no block above the line: it would repeat Rörelseresultat.
  result_after_financial: Decimal | None


def income_statement_layout(report: Mapping[str, Any]) -> IncomeStatementLayout:
  """incomeStatementLayout: the resultaträkning below the rörelsekostnader."""
  operating_result = round_ore(report["total_revenue"] - report["total_expenses"])
  # A section is one kontogrupp (or the generator's catch-all), so its first row places all of it.
  class8 = [
    Class8Block(group, sections, round_ore(sum((s["subtotal"] for s in sections), Decimal(0))))
    for group, sections in split_class8(report["financial_sections"], lambda s: s["rows"][0]["account_number"] if s["rows"] else "")
  ]
  above = [block.total for block in class8 if block.group.above_result_after_financial]
  return IncomeStatementLayout(operating_result, class8, round_ore(sum(above, operating_result)) if above else None)


def build_income_statement_pdf_model(report: Mapping[str, Any]) -> dict[str, Any]:
  """buildIncomeStatementPdfModel: the groups, and the summary in ÅRL bilaga 2's order that the Excel's Sammanfattning also
  reads. 88xx and 89xx appear only when booked outside the year-end close."""
  layout = income_statement_layout(report)
  summary: list[dict[str, Any]] = [{"label": "Rörelseresultat", "amount": layout.operating_result}]
  if layout.result_after_financial is not None:
    summary.append({"label": RESULT_AFTER_FINANCIAL_LABEL, "amount": layout.result_after_financial})
  labels = {"bokslutsdispositioner": "Bokslutsdispositioner", "skatter": "Skatt på årets resultat"}
  summary += [{"label": labels[block.group.key], "amount": block.total} for block in layout.class8 if block.group.key in labels]
  summary.append({"label": NET_RESULT_LABEL, "amount": report["net_result"], "emphasis": True})
  return {
    "groups": [
      {"heading": "Rörelseintäkter", "sections": report["revenue_sections"], "total_label": "Summa rörelseintäkter", "total": report["total_revenue"]},
      {
        "heading": "Rörelsekostnader",
        "sections": report["expense_sections"],
        "total_label": "Summa rörelsekostnader",
        "total": report["total_expenses"],
        "negate": True,
      },
      *({"heading": block.group.heading, "sections": block.sections, "total_label": block.group.total_label, "total": block.total} for block in layout.class8),
    ],
    "summary": summary,
  }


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
    "summary": [{"label": row["label"], "amount": pdf_amount(row["amount"]), "emphasis": row.get("emphasis", False)} for row in summary],
    "generated": format_date_sv(datetime.now(UTC).isoformat()),
  }


async def render_financial_statement_pdf(**kwargs: Any) -> bytes:
  return await render_pdf("reports/financial_statement.html", financial_statement_context(**kwargs), [TEMPLATES_DIR])
