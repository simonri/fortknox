"""src/lib/branding/__tests__/popup-outcome-page.test.ts. The page is also pinned byte for byte by the parity fixture
(parity/tenancy/test_parity_attribution.py)."""

import re
from dataclasses import replace

from api.companies.standalone_page import PopupOutcomePage, render_popup_outcome_page

BASE = PopupOutcomePage(
  title="Anslutningen misslyckades",
  note="Du kan stänga det här fönstret.",
  script='window.opener.postMessage({ type: "x" }, "https://app.example")',
  csp_nonce="nonce-123",
)


class TestRenderPopupOutcomePage:
  def test_is_a_whole_document_with_the_heading_the_sentence_and_the_quiet_line(self) -> None:
    html = render_popup_outcome_page(replace(BASE, message="Anslutningen gäller ett annat företag."))
    assert html.startswith("<!DOCTYPE html>")
    assert '<html lang="sv">' in html
    assert '<meta charset="utf-8">' in html
    assert "<title>Anslutningen misslyckades</title>" in html
    assert "<h1>Anslutningen misslyckades</h1>" in html
    assert '<p class="lede">Anslutningen gäller ett annat företag.</p>' in html
    assert '<p class="note">Du kan stänga det här fönstret.</p>' in html

  def test_leaves_the_sentence_out_when_there_is_none(self) -> None:
    assert 'class="lede"' not in render_popup_outcome_page(BASE)

  def test_runs_the_callers_script_and_only_that_one_under_the_requests_nonce(self) -> None:
    html = render_popup_outcome_page(BASE)
    assert f'<script nonce="nonce-123">{BASE.script}</script>' in html
    assert len(re.findall("<script", html)) == 1
    assert "window.close" not in html

  def test_writes_the_texts_as_text_never_as_markup(self) -> None:
    html = render_popup_outcome_page(replace(BASE, title="A <b>title</b>", message="</script><img src=x onerror=alert(1)> & more", note="<i>note</i>"))
    assert "<img" not in html
    assert "<b>" not in html
    assert "<i>" not in html
    assert "&lt;/script&gt;&lt;img src=x onerror=alert(1)&gt; &amp; more" in html

  def test_cannot_leave_the_nonce_attribute(self) -> None:
    html = render_popup_outcome_page(replace(BASE, csp_nonce='a"><script>alert(1)</script>'))
    assert "<script>alert(1)</script>" not in html
    assert 'nonce="a&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;"' in html
