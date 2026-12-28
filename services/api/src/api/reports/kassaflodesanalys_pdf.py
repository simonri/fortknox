"""The kassaflödesanalys PDF (port of src/lib/reports/kassaflodesanalys-pdf-template.tsx): the K3 chapter 7 statement in the order
and wording of KASSAFLODESANALYS_LAYOUT, beside the year before when the report carries one."""

from collections.abc import Mapping
from typing import Any

from api.common.pdf.number_text import format_date_sv, pdf_amount
from api.common.pdf.render import render_pdf
from api.reports.financial_statement_pdf import period_label
from api.reports.kassaflodesanalys_layout import KASSAFLODESANALYS_LAYOUT, LayoutRow
from api.reports.reskontra_pdf import TEMPLATES_DIR, company_header

type Year = Mapping[str, Any]

_SECTIONS = (
  ("lopande", "Den löpande verksamheten"),
  ("investering", "Investeringsverksamheten"),
  ("finansiering", "Finansieringsverksamheten"),
  ("likvida_medel", None),
)
# The parts of likvida medel K3 7.18 names.
_COMPOSITION = (
  ("kassamedel", "Kassamedel"),
  ("bank", "Disponibla tillgodohavanden hos banker och kreditinstitut"),
  ("kortfristiga_placeringar", "Kortfristiga placeringar"),
  ("koncernkonto", "Andel av medel på koncernkonto"),
)


def _year_label(year: Year) -> str:
  """2026, or 2025/26 for a broken year."""
  start, end = year["period_start"][:4], year["period_end"][:4]
  return end if start == end else f"{start}/{end[2:]}"


def kassaflodesanalys_pdf_context(*, report: Mapping[str, Any], company: Mapping[str, Any], generated_at: str) -> dict[str, Any]:
  current = report["statement"]["current"]
  previous = report["statement"]["previous"]
  years: list[Year] = [year for year in (current, previous) if year is not None]

  def amounts(key: str) -> list[str]:
    return [pdf_amount(year["amounts"][key]) for year in years]

  def at_year_end(part: str) -> list[str]:
    return [pdf_amount(year["likvida_medel"]["ub"][part]) for year in years]

  def label(row: LayoutRow) -> str:
    if row.key != "ovriga_poster":
      return row.label
    accounts = dict.fromkeys(account for year in years for account in year["unclassified_accounts"])
    return f"{row.label} (konto {', '.join(accounts)})"

  shown = [row for row in KASSAFLODESANALYS_LAYOUT if row.always_show or any(year["amounts"][row.key] != 0 for year in years)]
  liquid, reconciled = current["likvida_medel"], current["reconciliation"]
  return {
    "title": "Kassaflödesanalys",
    "company": company_header(company),
    "period": period_label({"start": report["period_start"], "end": report["period_end"]}),
    "years": [_year_label(year) for year in years],
    "sections": [
      {
        "heading": heading,
        "rows": [{"label": label(row), "kind": row.kind, "amounts": amounts(row.key)} for row in shown if row.section == section],
      }
      for section, heading in _SECTIONS
    ],
    "composition": [
      {"label": name, "amounts": at_year_end(part)} for part, name in _COMPOSITION if any(year["likvida_medel"]["ub"][part] != 0 for year in years)
    ],
    "liquid_total": at_year_end("total"),
    "koncernkonto_note": liquid["definition"]["koncernkonto_included"] and liquid["ub"]["koncernkonto"] != 0,
    "is_reconciled": reconciled["is_reconciled"],
    "reconciliation": [
      ("Ingående saldo", pdf_amount(current["amounts"]["likvida_medel_ib"])),
      ("Utgående saldo", pdf_amount(current["amounts"]["likvida_medel_ub"])),
      ("Faktisk förändring", pdf_amount(reconciled["delta_actual"])),
      ("Beräknad förändring", pdf_amount(reconciled["delta_calculated"])),
    ],
    "mismatch": pdf_amount(reconciled["mismatch_amount"]),
    "generated": format_date_sv(generated_at),
  }


async def render_kassaflodesanalys_pdf(*, report: Mapping[str, Any], company: Mapping[str, Any], generated_at: str) -> bytes:
  context = kassaflodesanalys_pdf_context(report=report, company=company, generated_at=generated_at)
  return await render_pdf("reports/kassaflodesanalys.html", context, [TEMPLATES_DIR])
