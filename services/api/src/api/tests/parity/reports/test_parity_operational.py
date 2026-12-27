"""The text of the operational reports' and the reskontra's PDFs and the personnummer mask against Node (docs/port/tools/parity/record_reports_operational.py):
each PDF letter for letter in its order, and the header and footer of every page. The two break the page at different lines."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pypdfium2
import pytest
from api.common.pdf.number_text import format_date_sv
from api.reports import operational_report_pdf
from api.reports.owner_identity_mask import mask_owner_personnummer, redact_personnummer
from api.reports.reskontra_pdf import render_reskontra_pdf

STAMP = datetime(2026, 8, 29, 10, tzinfo=UTC)


async def render(kind: str, props: dict[str, Any]) -> bytes:
  report, company = props["report"], props["company"]
  if kind == "BalansrapportPDF":
    return await operational_report_pdf.render_balansrapport_pdf(report, company)
  if kind == "ResultatrapportPDF":
    return await operational_report_pdf.render_resultatrapport_pdf(report, company, filter_note=props.get("filterNote"))
  return await operational_report_pdf.render_dimension_cross_pdf(report, company, measure_note=props["measureNote"])


TITLES = {"BalansrapportPDF": "Balansrapport", "ResultatrapportPDF": "Resultatrapport", "DimensionCrossPDF": "Resultat"}


def assert_same_text(pdf: bytes, printed: list[list[str]], title: str, company: dict[str, Any]) -> None:
  pages = [page.get_textpage().get_text_range().split() for page in pypdfium2.PdfDocument(pdf)]
  assert len(pages) == len(printed)
  footer = len((company["company_name"] or "").split()) + (2 if company["org_number"] else 0) + len("Genererad 2026-08-29 · Sida 1 av 2".split())
  ours: list[str] = []
  theirs: list[str] = []
  for page, words in zip(pages, printed, strict=True):
    # react-pdf hyphenates a word that does not fit its column; WeasyPrint does not.
    expected = [word.replace("\ufffe", "") for word in words]
    # WeasyPrint writes the page's header after its content, react-pdf before it.
    start = page.index(title)
    header = page[start:-footer]
    assert header == expected[: len(header)]
    assert page[-footer:] == expected[-footer:]
    ours += page[:start]
    theirs += expected[len(header) : -footer]
  # Cells that touch in react-pdf's narrower columns read as one word.
  assert "".join(ours) == "".join(theirs)


@pytest.mark.asyncio
@pytest.mark.parametrize("index", range(38))
async def test_the_pdf_prints_the_same_text(parity_fixture: Any, monkeypatch: pytest.MonkeyPatch, index: int) -> None:
  monkeypatch.setattr(operational_report_pdf, "format_date_sv", lambda _now: format_date_sv(STAMP.isoformat()))
  case = parity_fixture("reports/operational_pdf.expected.json.gz").cases[index]
  kind, props = case.args
  assert_same_text(await render(kind, props), case.result, TITLES[kind], props["company"])


@pytest.mark.asyncio
@pytest.mark.parametrize("index", range(12))
async def test_the_reskontra_prints_the_same_text(parity_fixture: Any, index: int) -> None:
  case = parity_fixture("reports/reskontra_pdf.expected.json.gz").cases[index]
  _, props = case.args
  pdf = await render_reskontra_pdf(
    title=props["title"],
    counterparty_label=props["counterpartyLabel"],
    as_of_date=props["asOfDate"],
    aging=props["aging"],
    totals=props["totals"],
    unpaid_count=props["unpaidCount"],
    unconverted_fx_count=props["unconvertedFxCount"],
    company=props["company"],
    generated_at=props["generatedAt"],
    invoices=props.get("invoices", ()),
  )
  assert_same_text(pdf, case.result, props["title"], props["company"])


def test_the_owners_personnummer_masked(parity_fixture: Any, assert_parity: Callable[..., None]) -> None:
  def masked(value: Any, personnummer: str | None) -> dict[str, Any]:
    return {"masked": mask_owner_personnummer(personnummer), "redacted": redact_personnummer(value, personnummer)}

  assert_parity(masked, parity_fixture("reports/owner_mask.expected.json.gz"))
