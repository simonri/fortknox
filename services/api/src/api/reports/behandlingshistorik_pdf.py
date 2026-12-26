"""The behandlingshistorik as a printable document (port of src/lib/reports/behandlingshistorik-pdf-template.tsx; BFL 5 kap. 11 §,
BFNAR 2013:2 punkt 9.16): the system changes first (short, the context), then the bokföringsposter in registreringsordning (long,
the body), then the decisions."""

from collections.abc import Mapping
from typing import Any

from api.common.pdf.render import render_pdf
from api.reports.behandlingshistorik import format_stockholm_timestamp
from api.reports.behandlingshistorik_types import (
  BEHANDLINGSHISTORIK_CATEGORIES,
  BEHANDLINGSHISTORIK_CATEGORY_LABELS,
  BehandlingshistorikEvent,
)
from api.reports.reskontra_pdf import TEMPLATES_DIR, company_header

_ASCII = str.maketrans({"→": "->", "−": "-"})


def pdf_text(value: str) -> str:
  """pdfText: an arrow or a true minus in ASCII, as Accounted prints them."""
  return value.translate(_ASCII)


def _row(event: BehandlingshistorikEvent) -> dict[str, str]:
  verified = event.get("verified")
  return {
    "time": format_stockholm_timestamp(event["occurred_at"]),
    "event": pdf_text(event["event"]),
    "object": pdf_text(event["object"] or ""),
    "actor": pdf_text(event["actor"]["label"]),
    "verified": pdf_text(f"Verifierat av databasen: {verified['label']}") if verified else "",
    "details": pdf_text(" · ".join(event["details"])),
  }


def behandlingshistorik_pdf_context(report: Mapping[str, Any]) -> dict[str, Any]:
  """What the template prints of a BehandlingshistorikReport."""
  period, company, selected = report["period"], report["company"], report.get("category_filter")
  sections: dict[str, list[dict[str, str]]] = {"system": [], "verifikation": [], "beslut": []}
  for event in report["events"]:
    sections[event["category"] if event["category"] in sections else "system"].append(_row(event))
  generated = format_stockholm_timestamp(report["generated_at"])
  scope = "Hela räkenskapsåret" if report["mode"] == "fiscal_year" else f"{report['range']['from']} till {report['range']['to']}"
  category = f" · Kategori: {', '.join(BEHANDLINGSHISTORIK_CATEGORY_LABELS[c] for c in selected)}" if selected else ""
  return {
    "title": f"Behandlingshistorik {period['name']}",
    "company": company_header({"company_name": company["name"], "org_number": company["org_number"]}),
    "subtitle": f"{period['name']} ({period['start']} till {period['end']}) · Urval: {scope}{category}",
    "generated": generated,
    "meta": [
      ("Genererad", generated),
      ("Programversion", "okänd" if report["app_version"] is None else report["app_version"]),
      ("Antal händelser", str(report["total_events"])),
      ("Källor", "Verifikationer, oföränderlig ändringslogg, rättelselogg, importer, beslutslogg"),
    ],
    "summary": " · ".join(
      f"{BEHANDLINGSHISTORIK_CATEGORY_LABELS[c]} {report['by_category'][c]}" for c in BEHANDLINGSHISTORIK_CATEGORIES if report["by_category"][c] > 0
    ),
    "system_events": sections["system"],
    "voucher_events": sections["verifikation"],
    "decision_events": sections["beslut"],
  }


async def render_behandlingshistorik_pdf(report: Mapping[str, Any]) -> bytes:
  return await render_pdf("reports/behandlingshistorik.html", behandlingshistorik_pdf_context(report), [TEMPLATES_DIR])
