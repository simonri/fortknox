"""src/lib/bokslut/arsredovisning/__tests__/arsredovisning-k3-pdf.test.ts. The TS asserts only that a file comes out; these
also read what the case is about."""

from typing import cast

import pytest
from api.annual_report.arsredovisning_k3_pdf import render_arsredovisning_k3_pdf
from api.annual_report.arsredovisning_pdf import render_arsredovisning_pdf
from api.annual_report.types import ArsredovisningData
from api.tests.annual_report.report_data import minimal_k3_data, pdf_pages, pdf_text, without_k3_statements
from api.tests.invoicing.pdf_doc import page_count

WATERMARK = "GRANSKNINGSUTKAST"


class TestArsredovisningK3Pdf:
  @pytest.mark.asyncio
  async def test_renders_a_minimal_k3_report(self) -> None:
    pdf = await render_arsredovisning_k3_pdf(cast(ArsredovisningData, minimal_k3_data()))
    assert pdf.startswith(b"%PDF")
    assert page_count(pdf) == 9

  def test_prints_the_comparison_column_when_there_is_a_previous_period(self) -> None:
    data = minimal_k3_data()
    assert "2024-12-31" not in pdf_text(data)
    data["previous_period"] = {"id": "fp-2024", "name": "2024", "period_start": "2024-01-01", "period_end": "2024-12-31"}
    data["resultatrakning"] = [row if row.get("is_heading") else {**row, "previous": 100_000} for row in data["resultatrakning"]]
    text = pdf_text(data)
    assert "Post 2025-12-31 2024-12-31" in text
    assert "Nettoomsättning 500 000 100 000" in text

  def test_prints_a_cash_flow_that_does_not_reconcile(self) -> None:
    data = minimal_k3_data()
    reconciled = pdf_text(data)
    data["kassaflodesanalys"]["reconciliation"] |= {"is_reconciled": False, "mismatch_amount": 100}
    assert "Kassaflödesanalys (kr)" in reconciled
    assert pdf_text(data) != reconciled

  def test_leaves_out_the_cash_flow_and_the_equity_statement_when_absent(self) -> None:
    pages = pdf_pages(without_k3_statements(minimal_k3_data()))
    assert len(pages) == 7
    assert "Kassaflödesanalys" not in "\n".join(pages)

  def test_prints_the_fallback_when_nobody_signs(self) -> None:
    assert "Inga undertecknare är registrerade ännu." in pdf_text(minimal_k3_data() | {"signatures": []})

  def test_marks_every_page_as_a_draft_for_review(self) -> None:
    data = minimal_k3_data()
    # A continuation page too: the mark repeats where a section breaks.
    data["noter"] = [{"number": n, "title": f"Not {n}", "body": "Rad\n" * 12} for n in range(1, 7)]
    pages = pdf_pages(data)
    assert len(pages) > 9
    assert [page.count(WATERMARK) for page in pages] == [1] * len(pages)

  def test_does_not_mark_the_k2_document(self) -> None:
    data = without_k3_statements(minimal_k3_data()) | {"accounting_framework": "k2"}
    assert WATERMARK not in pdf_text(data)

  def test_prints_every_signature(self) -> None:
    signatures = [
      {"role": "Styrelseledamot", "name": "Anna Andersson", "signed_at": None},
      {"role": "Styrelseledamot", "name": "Bo Bengtsson", "signed_at": "2026-06-15"},
      {"role": "VD", "name": "Cecilia Carlsson", "signed_at": None},
    ]
    text = pdf_text(minimal_k3_data() | {"signatures": signatures}, mode="signing")
    assert all(signature["name"] in text for signature in signatures)
    assert "2026-06-15" in text


class TestArsredovisningPdf:
  @pytest.mark.asyncio
  async def test_the_k2_document_renders_the_same_report(self) -> None:
    data = without_k3_statements(minimal_k3_data()) | {"accounting_framework": "k2"}
    assert page_count(await render_arsredovisning_pdf(cast(ArsredovisningData, data))) == 7
