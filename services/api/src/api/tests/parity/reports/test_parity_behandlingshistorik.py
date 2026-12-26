"""The behandlingshistorik's category labels and the words of its PDF against Node
(docs/port/tools/parity/record_reports_behandlingshistorik.py). The words are compared without their order: react-pdf and WeasyPrint
write the same text in another order and break lines and pages elsewhere."""

import asyncio
from collections import Counter
from typing import Any

import pypdfium2
import pytest
from api.reports.behandlingshistorik_pdf import pdf_text, render_behandlingshistorik_pdf
from api.reports.behandlingshistorik_types import BEHANDLINGSHISTORIK_CATEGORIES, BEHANDLINGSHISTORIK_CATEGORY_LABELS

HYPHEN = "\ufffe"
"""What pypdfium2 reads where react-pdf hyphenated a word at the end of a line."""


def printed_pages(report: dict[str, Any]) -> list[list[str]]:
  document = pypdfium2.PdfDocument(asyncio.run(render_behandlingshistorik_pdf(report)))
  return [page.get_textpage().get_text_range().split() for page in document]


def recorded_pages(result: list[list[str]]) -> list[list[str]]:
  return [[word.replace(HYPHEN, "") for word in page] for page in result]


def words(pages: list[list[str]]) -> Counter[str]:
  return Counter(word for page in pages for word in page)


def test_the_category_labels(parity_fixture: Any) -> None:
  [case] = parity_fixture("reports/behandlingshistorik_labels.expected.json.gz").cases
  assert [[c, BEHANDLINGSHISTORIK_CATEGORY_LABELS[c]] for c in BEHANDLINGSHISTORIK_CATEGORIES] == case.result


def test_pdf_text(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(pdf_text, parity_fixture("reports/behandlingshistorik_printed.expected.json.gz"))


@pytest.mark.parametrize("index", range(4))
def test_the_pdf_prints_the_same_words(parity_fixture: Any, index: int) -> None:
  case = parity_fixture("reports/behandlingshistorik_pdf.expected.json.gz").cases[index]
  ours, theirs = printed_pages(case.args[0]), recorded_pages(case.result)
  assert (len(ours), words(ours)) == (len(theirs), words(theirs))


def test_a_long_report_prints_every_row_the_same(parity_fixture: Any) -> None:
  """The pages break elsewhere, so what repeats on each (header, table head, footer) is compared once."""
  case = parity_fixture("reports/behandlingshistorik_pdf.expected.json.gz").cases[4]
  ours, theirs = printed_pages(case.args[0]), recorded_pages(case.result)
  assert set(words(ours)) == set(words(theirs)) | {str(len(ours))}
  rows = {f"A{n}" for n in range(220)} | {"Rad", "bokförd", "Bank"}
  assert {w: n for w, n in words(ours).items() if w in rows} == {w: n for w, n in words(theirs).items() if w in rows}
  assert words(ours)["Rad"] == 220
