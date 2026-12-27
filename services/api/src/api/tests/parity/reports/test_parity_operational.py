"""The text of the operational reports' PDFs and the personnummer mask against Node (docs/port/tools/parity/record_reports_operational.py):
each PDF letter for letter in its order, and the header and footer of every page. The two break the page at different lines."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pypdfium2
import pytest
from api.common.pdf.number_text import format_date_sv
from api.reports import operational_report_pdf
from api.reports.owner_identity_mask import mask_owner_personnummer, redact_personnummer

STAMP = datetime(2026, 8, 29, 10, tzinfo=UTC)


async def render(kind: str, props: dict[str, Any]) -> bytes:
  report, company = props["report"], props["company"]
  if kind == "BalansrapportPDF":
    return await operational_report_pdf.render_balansrapport_pdf(report, company)
  if kind == "ResultatrapportPDF":
    return await operational_report_pdf.render_resultatrapport_pdf(report, company, filter_note=props.get("filterNote"))
  return await operational_report_pdf.render_dimension_cross_pdf(report, company, measure_note=props["measureNote"])


@pytest.mark.asyncio
@pytest.mark.parametrize("index", range(38))
async def test_the_pdf_prints_the_same_text(parity_fixture: Any, monkeypatch: pytest.MonkeyPatch, index: int) -> None:
  monkeypatch.setattr(operational_report_pdf, "format_date_sv", lambda _now: format_date_sv(STAMP.isoformat()))
  case = parity_fixture("reports/operational_pdf.expected.json.gz").cases[index]
  kind, props = case.args
  pages = [page.get_textpage().get_text_range().split() for page in pypdfium2.PdfDocument(await render(kind, props))]
  assert len(pages) == len(case.result)

  company = props["company"]
  footer = len((company["company_name"] or "").split()) + (2 if company["org_number"] else 0) + len("Genererad 2026-08-29 · Sida 1 av 2".split())
  title = {"BalansrapportPDF": "Balansrapport", "ResultatrapportPDF": "Resultatrapport", "DimensionCrossPDF": "Resultat"}[kind]
  ours: list[str] = []
  theirs: list[str] = []
  for page, printed in zip(pages, case.result, strict=True):
    # react-pdf hyphenates a word that does not fit its column; WeasyPrint does not.
    expected = [word.replace("\ufffe", "") for word in printed]
    # WeasyPrint writes the page's header after its content, react-pdf before it.
    start = page.index(title)
    header = page[start:-footer]
    assert header == expected[: len(header)]
    assert page[-footer:] == expected[-footer:]
    ours += page[:start]
    theirs += expected[len(header) : -footer]
  # Cells that touch in react-pdf's narrower columns read as one word.
  assert "".join(ours) == "".join(theirs)


def test_the_owners_personnummer_masked(parity_fixture: Any, assert_parity: Callable[..., None]) -> None:
  def masked(value: Any, personnummer: str | None) -> dict[str, Any]:
    return {"masked": mask_owner_personnummer(personnummer), "redacted": redact_personnummer(value, personnummer)}

  assert_parity(masked, parity_fixture("reports/owner_mask.expected.json.gz"))
