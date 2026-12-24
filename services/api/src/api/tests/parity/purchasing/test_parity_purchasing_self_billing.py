"""Parity of the self-billing document with Accounted (recorded by docs/port/tools/parity/record_purchasing_self_billing.py):
the VAT summary, the file name, and the words of the rendered PDF. The words are compared as a sorted list: react-pdf and
WeasyPrint write the same text in another order (table cells, the running footer) and break lines at other widths."""

import re
from decimal import Decimal
from typing import Any

import pypdfium2 as pdfium
import pytest
from api.common.pdf.render import render_pdf_sync
from api.supplier_invoices.self_billing.branding import DEFAULT_SELF_BILLING_BRANDING
from api.supplier_invoices.self_billing.render import _TEMPLATES, _template_context, self_billing_pdf_filename, self_billing_vat_summary
from api.tests.purchasing import purchasing_fakes


@pytest.fixture(autouse=True)
def owner_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
  purchasing_fakes.install(monkeypatch)


def _vat_summary(items: list[dict[str, Any]]) -> list[dict[str, Decimal]]:
  return [{key: Decimal(str(value)) for key, value in row.items()} for row in self_billing_vat_summary(items)]


def _filename(input_: dict[str, Any]) -> str:
  return self_billing_pdf_filename(number=input_["number"], is_credit_note=input_["isCreditNote"], seller_name=input_["sellerName"])


def _words(input_: dict[str, Any]) -> list[str]:
  context = _template_context(input_["invoice"], input_["items"], input_["snapshot"], DEFAULT_SELF_BILLING_BRANDING)
  doc = pdfium.PdfDocument(render_pdf_sync("self_billing.html", context, [_TEMPLATES]))
  try:
    return " ".join(page.get_textpage().get_text_range() for page in doc).split()
  finally:
    doc.close()


class TestSelfBillingParity:
  def test_vat_summary_matches_ts(self, parity_fixture: Any, assert_parity: Any) -> None:
    assert_parity(_vat_summary, parity_fixture("purchasing/self_billing_vat_summary.expected.json.gz"))

  def test_pdf_filename_matches_ts(self, parity_fixture: Any, assert_parity: Any) -> None:
    assert_parity(_filename, parity_fixture("purchasing/self_billing_pdf_filename.expected.json.gz"))

  @pytest.mark.parametrize("index", [0, 1])
  def test_the_rendered_pdf_says_the_same_as_the_ts_rendering(self, parity_fixture: Any, index: int) -> None:
    case = parity_fixture("purchasing/self_billing_pdf_text.expected.json.gz").cases[index]
    assert sorted(_words(case.args[0])) == sorted(case.result)

  def test_a_document_of_several_pages_says_the_same_on_all_of_them(self, parity_fixture: Any) -> None:
    """The pages break elsewhere, so what repeats per page (the table head and the footer) is compared once."""
    case = parity_fixture("purchasing/self_billing_pdf_text.expected.json.gz").cases[2]
    ours, theirs = _words(case.args[0]), case.result
    assert set(ours) - {w for w in ours if re.fullmatch(r"\d", w)} == set(theirs) - {w for w in theirs if re.fullmatch(r"\d", w)}
    for word in ("Leverans", "234,5679", "407,41"):
      assert ours.count(word) == theirs.count(word) > 0, word
