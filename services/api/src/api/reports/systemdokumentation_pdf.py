"""The systemdokumentation as a printable document (port of src/lib/reports/systemdokumentation-pdf-template.tsx), section by section
after BFNAR 2013:2 kap. 9."""

from collections.abc import Mapping
from typing import Any

from api.common.format import intl_decimal
from api.common.pdf.render import render_pdf
from api.reports.behandlingshistorik import format_stockholm_timestamp
from api.reports.pdf_text import arrows_and_minus, arrows_and_minus_deep
from api.reports.reskontra_pdf import TEMPLATES_DIR, company_header

_ENTITY = {"enskild_firma": "Enskild firma", "aktiebolag": "Aktiebolag", "ideell_forening": "Ideell förening"}
_METHOD = {"accrual": "Faktureringsmetoden", "cash": "Kontantmetoden"}
_FRAMEWORK = {"k2": "K2", "k3": "K3"}
_MOMS = {"monthly": "Månad", "quarterly": "Kvartal", "yearly": "Helår"}
_ROLE = {"owner": "Ägare", "admin": "Administratör", "member": "Medlem", "viewer": "Läsare", "invoicer": "Fakturering"}
_CLASS = {
  1: "Tillgångar",
  2: "Eget kapital och skulder",
  3: "Rörelsens inkomster och intäkter",
  4: "Utgifter och kostnader för varor, material och vissa köpta tjänster",
  5: "Övriga externa rörelseutgifter och kostnader",
  6: "Övriga externa rörelseutgifter och kostnader",
  7: "Utgifter och kostnader för personal, avskrivningar m.m.",
  8: "Finansiella och andra inkomster och intäkter samt utgifter och kostnader",
  9: "Egna konton utanför BAS-strukturen",
}


def _named(labels: Mapping[str, str], value: str | None) -> str:
  return labels.get(value, value) if value else "-"


def _meta(report: Mapping[str, Any], generated: str) -> list[tuple[str, str]]:
  company, period = report["company"], report["period"]
  moms = f"Registrerad, {_named(_MOMS, company['moms_period']) if company['moms_period'] else 'period okänd'}"
  return [
    ("Genererad", generated),
    ("Programversion", report["app_version"] or "okänd"),
    ("Företagsform", _named(_ENTITY, company["entity_type"])),
    ("Bokföringsmetod", _named(_METHOD, company["accounting_method"])),
    ("Regelverk", _named(_FRAMEWORK, company["accounting_framework"])),
    ("Moms", moms if company["vat_registered"] else "Ej momsregistrerad"),
    ("Räkenskapsårets status", "Stängt" if period["is_closed"] else "Låst" if period["locked_at"] else "Öppet"),
    ("Bokföringen låst t.o.m.", report["rattelse_och_las"]["lock_date"] or "inget låsdatum"),
  ]


def _limit(value: float | None) -> str:
  return "inget" if value is None else f"{intl_decimal(value, locale='sv-SE', minimum_fraction_digits=2, maximum_fraction_digits=2)} kr"


def systemdokumentation_pdf_context(recorded: Mapping[str, Any]) -> dict[str, Any]:
  """What the template prints of build_systemdokumentation's report. The header names the year as it is stored."""
  report = {**arrows_and_minus_deep(recorded), "period": recorded["period"]}
  generated, company = format_stockholm_timestamp(report["generated_at"]), report["company"]
  per_source_type = report["verifikationsserier"]["per_source_type"]
  return {
    "author": recorded["company"]["name"] or "",
    "title": f"Systemdokumentation {report['period']['name']}",
    "company": company_header({"company_name": company["name"], "org_number": company["org_number"]}),
    "generated": generated,
    "report": report,
    "footer_period": arrows_and_minus(report["period"]["name"]),
    "meta": _meta(report, generated),
    "classes": [(row["account_class"], _CLASS.get(row["account_class"], ""), row["count"]) for row in report["kontoplan"]["class_summary"]],
    "series": [
      (letter, next(row["series_label"] for row in per_source_type if row["series"] == letter), [r["label"] for r in per_source_type if r["series"] == letter])
      for letter in sorted({row["series"] for row in per_source_type})
    ],
    "members": [(member["label"], _named(_ROLE, member["role"]), member["joined_at"][:10]) for member in report["behorigheter"]["members"]],
    "api_keys": [{**key, "limit": _limit(key["unattended_commit_limit"])} for key in report["behorigheter"]["api_keys"]],
  }


async def render_systemdokumentation_pdf(report: Mapping[str, Any]) -> bytes:
  """`report` is build_systemdokumentation's."""
  return await render_pdf("reports/systemdokumentation.html", systemdokumentation_pdf_context(report), [TEMPLATES_DIR])
