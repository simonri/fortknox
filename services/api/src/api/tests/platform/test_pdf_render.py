"""api.common.pdf.render, the WeasyPrint rendering base (PLAN 4.6): a module template extends pdf/base.html, gets
the invoice fonts embedded, escapes its values, and its text comes back out of the PDF through pypdfium2."""

import ctypes
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
import pytest
from api.common.pdf.render import FONTS_DIR, render_html, render_pdf


def first_char_font(pdf: bytes) -> str:
  """The name of the font the first character on page 1 is drawn with (FPDFText_GetFontInfo)."""
  doc = pdfium.PdfDocument(pdf)
  try:
    buffer = ctypes.create_string_buffer(256)
    flags = ctypes.c_int()
    textpage = doc[0].get_textpage()
    size = pdfium_c.FPDFText_GetFontInfo(textpage.raw, 0, buffer, 256, ctypes.byref(flags))
    return buffer.raw[: max(size - 1, 0)].decode()
  finally:
    doc.close()


def page_texts(pdf: bytes) -> list[str]:
  doc = pdfium.PdfDocument(pdf)
  try:
    return [doc[i].get_textpage().get_text_range() for i in range(len(doc))]
  finally:
    doc.close()


@pytest.fixture
def module_templates(tmp_path: Path) -> Path:
  (tmp_path / "faktura.html").write_text(
    """{% extends "pdf/base.html" %}
{% block body %}
<h1>Faktura {{ number }}</h1>
<p>{{ customer }}</p>
<table>{% for row in rows %}<tr><td>{{ row.text }}</td><td class="num">{{ row.amount }}</td></tr>{% endfor %}</table>
{% endblock %}""",
    encoding="utf-8",
  )
  return tmp_path


CONTEXT = {
  "number": "2026-0042",
  "customer": "Åkeri & Söner <AB>",
  "rows": [{"text": "Öres- och kronutjämning", "amount": "−0,40"}, {"text": "Konsulttjänst", "amount": "1 234,50"}],
}


class TestRenderPdf:
  def test_bundles_the_invoice_fonts_from_accounted(self) -> None:
    assert sorted(p.name for p in FONTS_DIR.glob("*.ttf")) == [
      f"{family}-{style}.ttf" for family in ("SourceSans3", "SourceSerif4") for style in ("Bold", "BoldItalic", "Italic", "Regular")
    ]

  def test_escapes_values_as_data(self, module_templates: Path) -> None:
    html = render_html("faktura.html", CONTEXT, [module_templates])
    assert "Åkeri &amp; Söner &lt;AB&gt;" in html
    assert 'font-family: "Source Sans 3"' in html

  @pytest.mark.asyncio
  async def test_renders_a_module_template_whose_swedish_text_survives_into_the_pdf(self, module_templates: Path) -> None:
    pdf = await render_pdf("faktura.html", CONTEXT, [module_templates])
    assert pdf.startswith(b"%PDF-")
    (text,) = page_texts(pdf)
    assert "Faktura 2026-0042" in text
    assert "Åkeri & Söner <AB>" in text
    assert "Öres- och kronutjämning" in text
    # U+2212 has a glyph in Source Sans 3 (Accounted #1982 lost it with Helvetica).
    assert "−0,40" in text
    assert "+Source-Sans-3" in first_char_font(pdf)  # the bundled face, embedded as a subset; not a system fallback

  def test_a_missing_context_value_fails_loudly(self, module_templates: Path) -> None:
    from jinja2 import UndefinedError

    with pytest.raises(UndefinedError):
      render_html("faktura.html", {"customer": "x", "rows": []}, [module_templates])
