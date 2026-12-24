"""The hand-made reports of the årsredovisning PDF tests (arsredovisning-k3-pdf, arsredovisning-pdf-sign and
flerarsoversikt-pdf.test.ts) and their readers of the document and the rendered file."""

from collections.abc import Iterable
from typing import Any

from api.annual_report.arsredovisning_k3_pdf import arsredovisning_k3_document
from api.annual_report.arsredovisning_pdf import arsredovisning_document
from api.annual_report.pdf_document import render_arsredovisning_html
from api.common.pdf.render import html_to_pdf
from api.tests.invoicing.pdf_doc import pdf_page_texts

type Row = dict[str, Any]

_DOCUMENTS = {"k2": arsredovisning_document, "k3": arsredovisning_k3_document}


def pdf_pages(data: Any, **options: Any) -> list[str]:
  """The rendered file's text per page, whitespace squeezed."""
  return pdf_page_texts(html_to_pdf(render_arsredovisning_html(_DOCUMENTS[data["accounting_framework"]](data, **options))))


def pdf_text(data: Any, **options: Any) -> str:
  return "\n".join(pdf_pages(data, **options))


def row(label: str, current: float | None, **extra: Any) -> Row:
  return {"label": label, "current": current, "previous": None, **extra}


def report(
  framework: str,
  *,
  management: Row,
  income: Iterable[Row],
  assets: Iterable[Row] = (),
  equity_liabilities: Iterable[Row] = (),
  notes: Iterable[tuple[str, str]] = (),
  period: Row | None = None,
) -> Row:
  return {
    "company": {"name": "Testbolaget AB", "org_number": "556677-8899", "entity_type": "aktiebolag", "registered_office": "Stockholm"},
    "fiscal_period": period or {"id": "fp1", "name": "2025", "period_start": "2025-01-01", "period_end": "2025-12-31"},
    "previous_period": None,
    "accounting_framework": framework,
    "forvaltningsberattelse": {
      "description": "Bolaget bedriver konsultverksamhet inom IT.",
      "important_events": "Inga väsentliga händelser.",
      "kontrollbalans_required": False,
      "resultatdisposition": "Styrelsen föreslår att årets resultat balanseras i ny räkning.",
      "proposed_dividend": 0,
      "agm_date": None,
      "member_disclosures": None,
      "agm_disposition_outcome": None,
      "agm_disposition_decision": None,
      **management,
    },
    "resultatrakning": list(income),
    "balansrakning": {"assets": list(assets), "equity_liabilities": list(equity_liabilities)},
    "noter": [{"number": number, "title": title, "body": body} for number, (title, body) in enumerate(notes, 1)],
    "signatures": [],
    "warnings": [],
    "disclosures": {},
  }


def disposition(**amounts: float) -> Row:
  zero = dict.fromkeys(("retained_earnings", "share_premium_reserve", "current_year_result", "total", "proposed_dividend", "carried_forward"), 0)
  return zero | amounts


def minimal_k3_data() -> Row:
  heading, total = {"is_heading": True}, {"is_total": True}
  data = report(
    "k3",
    management={
      "flerarsoversikt": [{"year": "2025", "net_revenue": 500_000, "result_after_financial": 300_000, "soliditet_pct": 80.0}],
      "egen_kapital_changes": [{"label": "Aktiekapital", "amount": 50_000}, {"label": "Årets resultat", "amount": 300_000}],
      "resultatdisposition_amounts": disposition(),
      "agm_date": "2026-06-15",
      "agm_disposition_outcome": "proposal_approved",
    },
    income=[
      row("Rörelseintäkter, lagerförändringar m.m.", None, **heading),
      row("Nettoomsättning", 500_000, indent=1),
      row("Summa rörelseintäkter, lagerförändringar m.m.", 500_000, **total),
      row("Rörelsekostnader", None, **heading),
      row("Råvaror och förnödenheter", -200_000, indent=1),
      row("Summa rörelsekostnader", -200_000, **total),
      row("Rörelseresultat", 300_000, **total),
      row("Årets resultat", 300_000, **total),
    ],
    assets=[
      row("Omsättningstillgångar", None, **heading),
      row("Kassa och bank", None, **heading, indent=1),
      row("Kassa och bank", 600_000, indent=2),
      row("Summa kassa och bank", 600_000, **total, indent=1),
      row("Summa tillgångar", 600_000, **total),
    ],
    equity_liabilities=[
      row("Eget kapital", None, **heading),
      row("Aktiekapital", 50_000, indent=2),
      row("Balanserat resultat", 250_000, indent=2),
      row("Årets resultat", 300_000, indent=2),
      row("Summa eget kapital", 600_000, **total),
      row("Summa eget kapital och skulder", 600_000, **total),
    ],
    notes=[
      ("Redovisnings- och värderingsprinciper", "Årsredovisningen är upprättad enligt BFNAR 2012:1."),
      ("Uppskjutna skatter", "Ingående saldo (2240): 50 000 kr\nÅrets förändring (8940): 20 600 kr\nUtgående saldo (2240): 70 600 kr"),
      ("Eventualförpliktelser", "Inga."),
    ],
  )
  operating = ("avskrivningar", "ovriga_ej_kassaflodesposter", "delta_kortfristiga_fordringar", "delta_varulager", "delta_kortfristiga_skulder")
  operating += ("skatt_betald", "koncernbidrag", "ovriga_poster")
  data["kassaflodesanalys"] = {
    "period_start": "2025-01-01",
    "period_end": "2025-12-31",
    "lopande": {"resultat_efter_finansiella_poster": 300_000, **dict.fromkeys(operating, 0), "total": 300_000},
    "investerings": {"forvarv_anlaggningar": 0, "avyttring_anlaggningar": 0, "kortfristiga_placeringar": 0, "total": 0},
    "finansierings": {"delta_lan": 0, "utdelningar": 0, "nyemission": 0, "erhallna_aktieagartillskott": 0, "total": 0},
    "total_cash_flow": 300_000,
    "unclassified_accounts": [],
    "reconciliation": {
      "opening_cash_1xxx": 300_000,
      "closing_cash_1xxx": 600_000,
      "delta_actual": 300_000,
      "delta_calculated": 300_000,
      "mismatch_amount": 0,
      "is_reconciled": True,
    },
  }
  data["equity_changes_statement"] = {
    "rows": [
      {"label": "Ingående aktiekapital", "amount": 50_000},
      {"label": "Ingående balanserade vinstmedel", "amount": 250_000},
      {"label": "Summa ingående eget kapital", "amount": 300_000},
      {"label": "Årets resultat", "amount": 300_000},
      {"label": "Summa utgående eget kapital", "amount": 600_000},
    ],
    "closing_total": 600_000,
  }
  return data


def without_k3_statements(data: Row) -> Row:
  return {key: value for key, value in data.items() if key not in ("kassaflodesanalys", "equity_changes_statement")}


def loss_year_data(framework: str) -> Row:
  return report(
    framework,
    period={"id": "fp1", "name": "Första räkenskapsåret 2025/2026", "period_start": "2025-10-14", "period_end": "2026-01-31"},
    management={
      "flerarsoversikt": [{"year": "2025/2026", "net_revenue": 0, "result_after_financial": -4684, "soliditet_pct": 100}],
      "egen_kapital_changes": [
        {"label": "Aktiekapital", "amount": 25_000},
        {"label": "Årets resultat", "amount": -4684},
        {"label": "Summa eget kapital", "amount": 20_316},
      ],
      "resultatdisposition": "Styrelsen föreslår att årets förlust balanseras i ny räkning.",
      "resultatdisposition_amounts": disposition(current_year_result=-4684, total=-4684, carried_forward=-4684),
      "agm_date": "2026-06-15",
      "agm_disposition_outcome": "proposal_approved",
    },
    income=[
      row("Rörelsekostnader", None, is_heading=True),
      row("Övriga externa kostnader", -4684, indent=1),
      row("Summa rörelsekostnader", -4684, is_total=True),
      row("Rörelseresultat", -4684, is_total=True),
      row("Årets resultat", -4684, is_total=True, semantic_key="income_statement_result"),
    ],
    assets=[row("Kassa och bank", 20_316, indent=2), row("Summa tillgångar", 20_316, is_total=True)],
    equity_liabilities=[
      row("Eget kapital", None, is_heading=True),
      row("Aktiekapital", 25_000, indent=2),
      row("Balanserat resultat", 0, indent=2),
      row("Årets resultat", -4684, indent=2, semantic_key="balance_sheet_current_year_result"),
      row("Summa fritt eget kapital", -4684, is_total=True, indent=1),
      row("Summa eget kapital", 20_316, is_total=True),
      row("Summa eget kapital och skulder", 20_316, is_total=True),
    ],
    notes=[("Redovisnings- och värderingsprinciper", "Årsredovisningen är upprättad enligt BFNAR 2016:10.")],
  )
