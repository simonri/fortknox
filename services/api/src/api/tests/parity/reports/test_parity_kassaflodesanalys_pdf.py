"""The text of the kassaflödesanalys PDF against Node (docs/port/tools/parity/record_reports_kassaflodesanalys_pdf.py): the
statement word for word in its order, and the header and footer of every page. The two break the page at different lines."""

from collections.abc import Mapping
from typing import Any

import pypdfium2
import pytest
from api.reports.kassaflodesanalys_pdf import render_kassaflodesanalys_pdf


def footer_length(company: Mapping[str, Any]) -> int:
  organisation = ["·", company["org_number"]] if company["org_number"] else []
  return len((company["company_name"] or "").split()) + len(organisation) + len("Genererad 2026-08-29 · Sida 1 av 2".split())


@pytest.mark.asyncio
@pytest.mark.parametrize("index", range(16))
async def test_the_pdf_prints_the_same_text(parity_fixture: Any, index: int) -> None:
  case = parity_fixture("reports/kassaflodesanalys_pdf.expected.json.gz").cases[index]
  report, company, generated_at = case.args
  pdf = await render_kassaflodesanalys_pdf(report=report, company=company, generated_at=generated_at)
  pages = [page.get_textpage().get_text_range().split() for page in pypdfium2.PdfDocument(pdf)]
  assert len(pages) == len(case.result)

  footer = footer_length(company)
  ours: list[str] = []
  theirs: list[str] = []
  for page, expected in zip(pages, case.result, strict=True):
    # WeasyPrint writes the page's header after its content, react-pdf before it.
    title = page.index("Kassaflödesanalys")
    header = page[title:-footer]
    assert header == expected[: len(header)]
    assert page[-footer:] == expected[-footer:]
    ours += page[:title]
    theirs += expected[len(header) : -footer]
  assert ours == theirs
