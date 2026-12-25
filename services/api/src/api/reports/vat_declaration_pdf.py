"""The momsdeklaration PDF for manual filing at skatteverket.se (port of src/lib/reports/vat-declaration-pdf-template.tsx): a reading
copy in hela kronor. Swedish in both locales: the labels are Skatteverket's form labels."""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.format import intl_decimal
from api.common.pdf.number_text import format_date_sv, pdf_number_text
from api.common.pdf.render import render_pdf
from api.reports.financial_statement_pdf import period_label as format_period
from api.reports.reskontra_pdf import TEMPLATES_DIR, company_header


def _kronor(amount: int) -> str:
  return pdf_number_text(intl_decimal(amount, locale="sv-SE", maximum_fraction_digits=0))


async def render_vat_declaration_pdf(
  *, rows: Sequence[Mapping[str, Any]], period: Mapping[str, str], period_label: str, company: Mapping[str, Any], generated_at: str
) -> bytes:
  """`rows` are build_manual_filing_rows'."""
  context = {
    "title": "Momsdeklaration",
    "company": company_header(company),
    "period_label": period_label,
    "period": format_period(period),
    "rows": [{**row, "amount": _kronor(row["amount"])} for row in rows],
    "generated": format_date_sv(generated_at),
  }
  return await render_pdf("reports/vat_declaration.html", context, [TEMPLATES_DIR])
