"""Port of src/lib/pdf/__tests__/bundled-fonts.test.ts: the bundled fonts keep every letter across documents.

lib/pdf/bundled-fonts.ts registered Source Sans 3 and Source Serif 4 with react-pdf once per process and warmed
fontkit's glyph cache, because embedding a document that used Å or Ö (composites of A and O) had left the plain A and
O glyphs without their characters, and the next document drew "Ordförande" as "rdförande". Fortknox's PDFs load the
same fonts through pdf/base.html's @font-face rules (api.common.pdf.render, DECISIONS 2026-12-08); the scenario is
kept: a document with only Å, Ä and Ö, then one with plain A and O, in the same process, in each family and weight.
"""

from pathlib import Path

import pytest
from api.common.pdf.render import render_pdf

from api.tests.platform.test_pdf_render import first_char_font, page_texts

pytestmark = pytest.mark.asyncio

FAMILIES = [("sans", "Source Sans 3", "+Source-Sans-3"), ("serif", "Source Serif 4", "+Source-Serif-4")]


@pytest.fixture
def lines_template(tmp_path: Path) -> Path:
  (tmp_path / "lines.html").write_text(
    """{% extends "pdf/base.html" %}
{% block style %}body { font-weight: {{ weight }}; }{% endblock %}
{% block body %}{% for line in lines %}<p>{{ line }}</p>{% endfor %}{% endblock %}""",
    encoding="utf-8",
  )
  return tmp_path


async def render(templates: Path, lines: list[str], font: str, weight: int) -> tuple[str, str]:
  pdf = await render_pdf("lines.html", {"lines": lines, "font": font, "weight": weight}, [templates])
  return " ".join(" ".join(page_texts(pdf)).split()), first_char_font(pdf)


class TestBundledFontsAcrossDocuments:
  @pytest.mark.parametrize(("font", "family", "embedded"), FAMILIES, ids=[f[1] for f in FAMILIES])
  async def test_draws_plain_a_and_o_after_a_document_that_only_used_a_ring_a_umlaut_and_o_umlaut(
    self, lines_template: Path, font: str, family: str, embedded: str
  ) -> None:
    for weight in (400, 700):
      text, face = await render(lines_template, ["Öst Åre Älv", "Łódź Żywiec"], font, weight)
      assert text == "Öst Åre Älv Łódź Żywiec"
      assert embedded in face  # the bundled face, not a system fallback
      text, face = await render(lines_template, ["Ordförande Anna Oxelösund", "Zebra LUKASZ"], font, weight)
      assert text == "Ordförande Anna Oxelösund Zebra LUKASZ"
      assert embedded in face
