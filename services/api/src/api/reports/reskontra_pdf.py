"""The kundreskontra / leverantörsreskontra PDF (port of src/lib/reports/reskontra-pdf-template.tsx)."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from api.common.invariants.org_number import format_org_number_display
from api.common.pdf.number_text import format_date_sv, pdf_amount
from api.common.pdf.render import render_pdf
from api.money import js_round2

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

AGING_COLUMNS: tuple[tuple[str, str], ...] = (
  ("current", "Ej förfallet"),
  ("days_1_30", "1-30 dgr"),
  ("days_31_60", "31-60 dgr"),
  ("days_61_90", "61-90 dgr"),
  ("days_90_plus", "90+ dgr"),
  ("total_outstanding", "Totalt"),
)


def company_header(company: Mapping[str, Any]) -> dict[str, Any]:
  """The company block of a report's header and footer."""
  return {
    "name": company.get("company_name") or "",
    "org_number": format_org_number_display(company["org_number"]) if company.get("org_number") else "",
    "vat_number": company.get("vat_number") or "",
  }


def reskontra_pdf_context(
  *,
  title: str,
  counterparty_label: str,
  as_of_date: str,
  aging: Sequence[Mapping[str, Any]],
  totals: Mapping[str, Any],
  unpaid_count: int,
  unconverted_fx_count: int,
  company: Mapping[str, Any],
  generated_at: str,
  invoices: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
  """What the template prints. The aging table is always SEK (it reconciles with 1510/2440) while the invoice table is in
  each invoice's own currency: the unit of each is stated, and a SEK column bridges them when the two can differ."""
  return {
    "title": title,
    "counterparty_label": counterparty_label,
    "as_of": format_date_sv(as_of_date),
    "generated": format_date_sv(generated_at),
    "company": company_header(company),
    "summary": [
      ("TOTALT UTESTÅENDE", f"{pdf_amount(totals['total_outstanding'])} kr"),
      ("EJ FÖRFALLET", f"{pdf_amount(totals['current'])} kr"),
      ("FÖRFALLET", f"{pdf_amount(totals['total_outstanding'] - totals['current'])} kr"),
      ("FAKTUROR", str(unpaid_count)),
    ],
    "aging_labels": [label for _, label in AGING_COLUMNS],
    "aging": [{"name": row["name"], "amounts": [pdf_amount(row[key]) for key, _ in AGING_COLUMNS]} for row in aging],
    "totals": [pdf_amount(totals[key]) for key, _ in AGING_COLUMNS],
    "invoices": [
      {
        **inv,
        "outstanding": pdf_amount(inv["outstanding"]),
        "outstanding_sek": None if inv["outstanding_sek"] is None else pdf_amount(inv["outstanding_sek"]),
      }
      for inv in invoices
    ],
    "has_foreign_currency": any(inv["currency"] != "SEK" for inv in invoices),
    "invoice_sek_total": pdf_amount(js_round2(sum((inv["outstanding_sek"] or Decimal(0) for inv in invoices), Decimal(0)))),
    "unconverted_fx_count": unconverted_fx_count,
  }


async def render_reskontra_pdf(**kwargs: Any) -> bytes:
  return await render_pdf("reports/reskontra.html", reskontra_pdf_context(**kwargs), [TEMPLATES_DIR])
