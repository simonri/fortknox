"""Parity of email_body_underlag with Accounted's email-body-underlag.tsx (recorded by
docs/port/tools/parity/record_purchasing_web04.py): the body text, the substance rule and the render model over the
characters JS and Python disagree on as whitespace and over UTF-16 lengths, and the rendered PDF's page text, which
pypdfium2 extracts from the react-pdf output at record time and from the WeasyPrint output here (PLAN 4.6)."""

import asyncio
import base64
from typing import Any

import pypdfium2 as pdfium
from api.supplier_invoices.email_body_underlag import build_email_body_underlag_model, email_body_to_text, is_substantive_body, render_email_body_underlag


def _model(input_: dict[str, Any], opts: dict[str, Any]) -> dict[str, Any] | None:
  model = build_email_body_underlag_model(input_, require_substantive=bool(opts.get("requireSubstantive")))
  if model is None:
    return None
  return {**model, "originals": [{**o, "bytes": base64.b64encode(o["bytes"]).decode("ascii")} for o in model["originals"]]}


def _pdf_text(input_: dict[str, Any], opts: dict[str, Any]) -> dict[str, Any] | None:
  out = asyncio.run(render_email_body_underlag(input_, require_substantive=bool(opts.get("requireSubstantive")), generated_at=opts.get("generatedAt")))
  if out is None:
    return None
  pdf = pdfium.PdfDocument(out["buffer"])
  return {"name": out["name"], "pages": [page.get_textpage().get_text_range() for page in pdf]}


class TestEmailBodyUnderlagParity:
  def test_email_body_to_text_matches_ts(self, parity_fixture: Any, assert_parity: Any) -> None:
    assert_parity(email_body_to_text, parity_fixture("purchasing/email_body_to_text.expected.json.gz"))

  def test_is_substantive_body_matches_ts(self, parity_fixture: Any, assert_parity: Any) -> None:
    assert_parity(is_substantive_body, parity_fixture("purchasing/is_substantive_body.expected.json.gz"))

  def test_build_email_body_underlag_model_matches_ts(self, parity_fixture: Any, assert_parity: Any) -> None:
    assert_parity(_model, parity_fixture("purchasing/email_body_underlag_model.expected.json.gz"))

  def test_rendered_pdf_text_matches_the_ts_rendering(self, parity_fixture: Any, assert_parity: Any) -> None:
    """The title, the uppercase header labels, the body lines, the truncation note and the footer (its text and the
    page numbering) read the same as in the react-pdf PDF for the same mail."""
    fixture = parity_fixture("purchasing/email_body_underlag_pdf_text.expected.json.gz")
    assert len(fixture.cases) == 2
    assert_parity(_pdf_text, fixture)
