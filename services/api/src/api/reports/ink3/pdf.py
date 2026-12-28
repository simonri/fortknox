"""The INK3 underlag as a PDF (port of src/lib/reports/ink3/pdf-template.tsx): what to type into Skatteverket's e-tjänst
Inkomstdeklaration 2, 3 och 4, ruta by ruta, with the field codes. A reading and record copy, never a filing: the first page is
signed in the e-tjänst, and the note says so. Swedish only: the rutor and their labels are Skatteverket's form labels."""

from collections.abc import Sequence
from typing import Any

from api.common.format import intl_decimal
from api.common.invariants.org_number import format_org_number_display
from api.common.pdf.number_text import format_date_sv, pdf_number_text
from api.common.pdf.render import render_pdf
from api.reports.ink3.presentation import ink3_sections, ink3_sign_mark
from api.reports.ink3.types import Ink3Field, Ink3Underlag
from api.reports.reskontra_pdf import TEMPLATES_DIR


def _shown(field: Ink3Field | None) -> str:
  """The printed value of a field: kronor, an X for a ticked box, text, or blank."""
  value = field["value"] if field else None
  if field is None or value is None or value is False:
    return ""
  if value is True:
    return "X"
  if isinstance(value, str):
    return value
  if field["datatyp"] == "Numeriskt_N":
    return f"{value} %"
  return "" if value == 0 else pdf_number_text(intl_decimal(value, locale="sv-SE", maximum_fraction_digits=0))


def _cell(field: Ink3Field | None) -> dict[str, Any]:
  waiting = bool(field and field["needsInput"])
  return {"code": field["code"] if field else "", "value": _shown(field) + (" *" if waiting else ""), "waiting": waiting}


def _rows(fields: Sequence[Ink3Field]) -> list[dict[str, Any]]:
  return [{"ruta": field["ruta"] or "", "label": f"{ink3_sign_mark(field)} {field['label']}".strip(), **_cell(field)} for field in fields]


def ink3_pdf_context(underlag: Ink3Underlag, *, generated_at: str) -> dict[str, Any]:
  sections = ink3_sections(underlag["fields"])
  company, year, stated = underlag["companyInfo"], underlag["fiscalYear"], underlag["allmannyttig"]
  suf = [
    ("INK3SUF Särskild uppgift: ändamål", sections["suf_purposes"]),
    ("INK3SUF Särskild uppgift: fastighet", sections["suf_property"]),
    ("INK3SUF Särskild uppgift: skattefri verksamhet", sections["suf_amounts"]),
  ]

  def tables(titled: Sequence[tuple[str, list[Ink3Field]]]) -> list[dict[str, Any]]:
    return [{"title": title, "rows": _rows(fields)} for title, fields in titled if fields]

  return {
    "title": "Inkomstdeklaration 3, underlag",
    "company": {"name": company["companyName"], "org_number": format_org_number_display(company["orgNumber"]) if company["orgNumber"] else ""},
    "year": f"Räkenskapsår {format_date_sv(year['start'])} till {format_date_sv(year['end'])}",
    "edition": f"Beskattningsperiod {underlag['beskattningsperiod']} · Fältkoder enligt {', '.join(underlag['fieldTable']['files'])}",
    "allmannyttig": "inte angivet" if stated is None else "ja" if stated else "nej",
    "waiting": sum(field["needsInput"] for field in underlag["fields"]),
    "balance": tables(
      [
        ("INK3R Räkenskapsschema: Tillgångar", sections["assets"]),
        ("INK3R Räkenskapsschema: Eget kapital, avsättningar och skulder", sections["equity_liabilities"]),
      ]
    ),
    "income_statement": [
      {"ruta": row["ruta"], "label": f"{row['sign']} {row['label']}", "booked": _cell(row["bokforing"]), "taxed": _cell(row["skattepliktig"])}
      for row in sections["income_statement"]
    ],
    "results": _rows(sections["results"]),
    "after": tables([("INK3S Skattemässiga justeringar", sections["ink3s"]), *(suf if underlag["sufApplicable"] else [])]),
    "warnings": underlag["warnings"],
    "generated": format_date_sv(generated_at),
  }


async def render_ink3_underlag_pdf(underlag: Ink3Underlag, *, generated_at: str) -> bytes:
  return await render_pdf("reports/ink3_underlag.html", ink3_pdf_context(underlag, generated_at=generated_at), [TEMPLATES_DIR])
