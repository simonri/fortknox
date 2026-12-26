"""The förenklat årsbokslut as the document the styrelse signs, in the layout of BFNAR 2010:1 bilaga 2 and BFN's example 5-2
(src/lib/bokslut/forenklat-arsbokslut/pdf.tsx): the förening's name, the räkenskapsår, the resultaträkning and balansräkning
with comparatives, the tilläggsupplysningar, then "Beslutat" with a date line and one signature and date line per
styrelseledamot (BFL 6 kap. 6 § with ÅRL 2 kap. 7 §, as BFNAR 2024:6 put it in bilaga 2). Never account numbers: the posts are
the document."""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from api.closing.forenklat_arsbokslut.service import ForenklatArsbokslut
from api.closing.forenklat_arsbokslut.types import K1StatementRow
from api.common.invariants.org_number import format_org_number_display
from api.common.pdf.number_text import format_date_sv, pdf_amount, pdf_text
from api.common.pdf.render import render_html, render_pdf

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
_TEMPLATE = "closing/forenklat_arsbokslut.html"

# Four blank signature blocks when no styrelseledamöter are recorded, as BFN's bilaga 2 shows A to D.
_BLANK_SIGNATORIES = [{"name": "Namnförtydligande", "role": None}] * 4


def _range(start: str, end: str) -> str:
  return f"{format_date_sv(start)} - {format_date_sv(end)}"


def _statement(title: str, rows: Sequence[K1StatementRow], heads: Sequence[str]) -> dict[str, Any]:
  """`heads` names the amount columns: the year's, and the comparison year's when there is one."""

  def amounts(row: K1StatementRow) -> list[str]:
    if row["kind"] == "rubrik":
      return []
    return [pdf_amount(value or 0) for value in (row["current"], row["previous"])[: len(heads)]]

  return {"title": title, "heads": heads, "rows": [{"kind": row["kind"], "label": row["label"], "amounts": amounts(row)} for row in rows]}


def _context(report: ForenklatArsbokslut) -> dict[str, Any]:
  period, previous = report["fiscal_period"], report["previous_period"]
  years = [period, previous] if previous else [period]
  spans = [_range(year["period_start"], year["period_end"]) for year in years]
  org_number = report["company"]["org_number"]
  return {
    "title": f"Förenklat årsbokslut {period['name']}",
    "company_name": report["company"]["name"],
    "org_number": format_org_number_display(org_number) if org_number else None,
    "span": spans[0],
    "statements": [
      _statement("Resultaträkning", report["resultatrakning"], spans),
      _statement("Balansräkning", report["balansrakning"], [format_date_sv(year["period_end"]) for year in years]),
    ],
    "notes": pdf_text(report["notes"]) if report["notes"] else None,
    "signatories": report["signatories"] or _BLANK_SIGNATORIES,
  }


def render_forenklat_arsbokslut_html(report: ForenklatArsbokslut) -> str:
  return render_html(_TEMPLATE, _context(report), [_TEMPLATES_DIR])


async def render_forenklat_arsbokslut_pdf(report: ForenklatArsbokslut) -> bytes:
  return await render_pdf(_TEMPLATE, _context(report), [_TEMPLATES_DIR])
