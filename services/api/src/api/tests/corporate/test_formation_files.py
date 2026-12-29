"""Port of src/lib/formation/__tests__/docx.test.ts (3), and the PDF of the same model (src/lib/formation/pdf.tsx has no TS test)."""

import io
import zipfile

import pypdfium2
import pytest
from api.corporate.formation.document_model import FormationDocument
from api.corporate.formation.docx import document_xml, render_docx
from api.corporate.formation.pdf import pdf_text, render_formation_pdf

DOC: FormationDocument = {
  "slug": "test",
  "title": "Bolagsordning för Test & Co AB",
  "subtitle": "Utkast",
  "blocks": [
    {"kind": "heading", "text": "1. Företagsnamn"},
    {"kind": "paragraph", "text": "Aktiebolagets företagsnamn är Test & Co AB."},
    {"kind": "list", "items": ["ett", "två"], "ordered": True},
    {"kind": "table", "head": ["Aktienummer", "Ägare"], "rows": [["1-500", "Test <Testsson>"]]},
    {"kind": "fields", "rows": [{"label": "Namn", "value": "Test"}]},
    {"kind": "signatures", "people": [{"name": "Test Testsson", "caption": "Stiftare"}]},
  ],
  "footer": "Mall från Fortknox",
}


class TestRenderDocx:
  @pytest.mark.asyncio
  async def test_writes_the_office_open_xml_parts_a_word_processor_needs(self) -> None:
    with zipfile.ZipFile(io.BytesIO(await render_docx(DOC))) as archive:
      assert archive.testzip() is None
      assert archive.namelist() == ["[Content_Types].xml", "_rels/.rels", "word/document.xml", "word/_rels/document.xml.rels", "word/footer1.xml"]

  @pytest.mark.asyncio
  async def test_is_byte_stable_for_the_same_document(self) -> None:
    assert await render_docx(DOC) == await render_docx(DOC)

  def test_escapes_xml_in_the_text(self) -> None:
    xml = document_xml(DOC)
    assert "Test &amp; Co AB" in xml
    assert "Test &lt;Testsson&gt;" in xml
    assert "<Testsson>" not in xml


@pytest.mark.asyncio
async def test_renders_every_block_and_the_page_number_as_pdf() -> None:
  pdf = await render_formation_pdf(DOC)
  (page,) = pypdfium2.PdfDocument(pdf)
  text = page.get_textpage().get_text_range()
  for expected in ("Bolagsordning för Test & Co AB", "Utkast", "1. Företagsnamn", "2.", "två", "Test <Testsson>", "Stiftare", "Mall från Fortknox", "1 / 1"):
    assert expected in text


def test_the_pdf_prints_plain_characters_for_arrows_minus_and_narrow_spaces() -> None:
  assert pdf_text("a\u2192b \u22125 1\u2009000\u202f000\u00a0kr") == "a->b -5 1 000 000 kr"
