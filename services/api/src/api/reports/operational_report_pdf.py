"""The PDFs of the operational reports (port of src/lib/reports/operational-report-pdf-template.tsx): the balansrapport, the
resultatrapport and the result across two dimensions."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from api.common.format import intl_decimal
from api.common.pdf.number_text import format_date_sv, pdf_amount, pdf_number_text
from api.common.pdf.render import render_pdf
from api.reports.financial_statement_pdf import period_label
from api.reports.latest_vouchers import LATEST_VOUCHERS_LABEL, format_latest_vouchers
from api.reports.report_budget import budget_disclosure
from api.reports.reskontra_pdf import TEMPLATES_DIR, company_header

CROSS_COLUMNS_PER_PAGE = 7
"""Value columns per page of the dimension cross: the width of a landscape A4 page."""
UNTAGGED_LABEL = "(Utan dimension)"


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


def resultatrapport_pdf_context(report: Mapping[str, Any], company: Mapping[str, Any], *, filter_note: str | None = None) -> dict[str, Any]:
  with_prior = report["prior_period"] is not None
  # Budget, Avvikelse and Avvikelse % need a landscape page.
  with_budget = (report.get("budget") or {}).get("applied") is True

  def percent(value: Any) -> str:
    return "" if value is None else pdf_number_text(f"{intl_decimal(value, minimum_fraction_digits=1, maximum_fraction_digits=1)} %")

  def amounts(current: Any, prior: Any, budget: Mapping[str, Any] | None) -> dict[str, Any]:
    compared = [pdf_amount(budget["budget"]), pdf_amount(budget["deviation"]), percent(budget["deviation_percent"])] if budget else ["", "", ""]
    return {"current": pdf_amount(current), "budget": compared if with_budget else [], "prior": pdf_amount(prior) if with_prior else None}

  def block(heading: str | None, rows: Sequence[Mapping[str, Any]], sum_label: str, of: Mapping[str, Any]) -> dict[str, Any]:
    return {
      "result_after_financial": None,
      "heading": heading,
      "rows": [{**row, **amounts(row["current_period"], row["prior_period"], row.get("budget"))} for row in rows],
      "sum": {"label": sum_label, **amounts(of["subtotal_current"], of["subtotal_prior"], of.get("subtotal_budget"))},
    }

  def blocks(group: Mapping[str, Any]) -> list[dict[str, Any]]:
    if not group.get("subgroups"):
      return [block(None, group["rows"], "Summa", group)]
    placed = [(sub["above_result_after_financial"], block(sub["label"], sub["rows"], sub["total_label"], sub)) for sub in group["subgroups"]]
    line = report.get("result_after_financial")
    between = [{"result_after_financial": {"label": line["label"], **amounts(line["current"], line["prior"], line.get("budget"))}}] if line else []
    return [*(b for above, b in placed if above), *between, *(b for above, b in placed if not above)]

  vouchers = format_latest_vouchers(report.get("latest_vouchers"))
  notes = (f"{LATEST_VOUCHERS_LABEL}: {vouchers}" if vouchers else None, filter_note, budget_disclosure(report.get("budget")))
  return {
    "title": "Resultatrapport",
    "company": company_header(company),
    "period": period_label(report["period"]),
    "notes": [note for note in notes if note],
    "with_budget": with_budget,
    "with_prior": with_prior,
    "groups": [{"label": group["class_label"], "blocks": blocks(group)} for group in report["groups"]],
    "result": {"label": "Beräknat resultat", **amounts(report["net_result_current"], report["net_result_prior"], report.get("net_result_budget"))},
    "generated": format_date_sv(datetime.now(UTC).isoformat()),
  }


async def render_resultatrapport_pdf(report: Mapping[str, Any], company: Mapping[str, Any], *, filter_note: str | None = None) -> bytes:
  context = resultatrapport_pdf_context(report, company, filter_note=filter_note)
  return await render_pdf("reports/resultatrapport.html", context, [TEMPLATES_DIR])


def dimension_cross_pdf_context(report: Mapping[str, Any], company: Mapping[str, Any], *, measure_note: str) -> dict[str, Any]:
  """Dimension A down, B across. Columns past a page's width continue on the next page with the row labels repeated: Totalt is
  the last column, and the Totalt row closes every page. `measure_note` says what the cells sum."""

  def label(value: Mapping[str, str | None]) -> str | None:
    if value["code"] is None:
      return UNTAGGED_LABEL
    return f"{value['code']} {value['name']}" if value["name"] else value["code"]

  columns = [*(label(column) for column in report["columns"]), "Totalt"]
  rows = [(label(row), [*report["cells"][i], report["row_totals"][i]]) for i, row in enumerate(report["rows"])]
  footer = [*report["column_totals"], report["total"]]

  def page(start: int) -> dict[str, Any]:
    shown = slice(start, start + CROSS_COLUMNS_PER_PAGE)
    return {
      "columns": columns[shown],
      "rows": [{"label": name, "amounts": [pdf_amount(value) for value in values[shown]]} for name, values in rows],
      "totals": [pdf_amount(value) for value in footer[shown]],
    }

  first, second = report["dim_a"]["name"], report["dim_b"]["name"]
  return {
    "title": f"Resultat per {first} och {second}",
    "axes": f"{first} / {second}",
    "company": company_header(company),
    "period": period_label(report["period"]),
    "measure_note": measure_note,
    "pages": [page(start) for start in range(0, len(columns), CROSS_COLUMNS_PER_PAGE)],
    "generated": format_date_sv(datetime.now(UTC).isoformat()),
  }


async def render_dimension_cross_pdf(report: Mapping[str, Any], company: Mapping[str, Any], *, measure_note: str) -> bytes:
  context = dimension_cross_pdf_context(report, company, measure_note=measure_note)
  return await render_pdf("reports/dimension_cross.html", context, [TEMPLATES_DIR])
