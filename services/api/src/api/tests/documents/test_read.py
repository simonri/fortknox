"""Ports of src/lib/documents/read/__tests__: lanes (9), text (6, two of them tables), vision (4), router (14), image (4),
pdf (5), office (2) and reader-unavailable (2), and src/lib/documents/__tests__/html-markup.test.ts (6, three of them
tables).

The TS tests mocked the sibling modules with vi.mock; here the router reaches them through their module objects, so a
test stands in for one with monkeypatch. The PDF cases make their PDFs in the test as the TS did (pdf-lib there,
WeasyPrint here) and read them with the real reader.
"""

import gzip
import io
import os
import re
import struct
import time
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import pytest
from api.ai.types import ExtractionOk, PdfDocument
from api.documents.html_markup import replace_blocks, replace_up_to_last_closer
from api.documents.read import image, office, pdf, router, vision
from api.documents.read.lanes import (
  HISTORY_AGE_DAYS,
  LEGACY_OFFICE_STAMPS,
  ReadPlan,
  history_reader_tier,
  is_acting_type,
  needs_read_on_demand,
  read_lane_for,
  read_plan_for,
)
from api.documents.read.pdf import PdfReadResult
from api.documents.read.text import html_to_text, read_text_document
from api.documents.read.types import ReaderUnavailableError, ReadOk, ReadOptions, ReadPage, ReadSkipped
from api.documents.read.vision import NO_TEXT, ImageReadOk, VisionOk, VisionSkipped, is_reader_commentary, read_image_with_model, transcribe_with_model
from api.settings import settings
from api.tests.fixtures.mail_html import MAIL_HTML_FIXTURES
from api.tests.fixtures.receipt_images import receipt_image
from PIL import Image
from weasyprint import HTML

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 9, 17, 12, 0, tzinfo=UTC)


def days_ago(n: int) -> str:
  return (NOW - timedelta(days=n)).isoformat().replace("+00:00", "Z")


# ── lanes.test.ts ────────────────────────────────────────────────────────────────────────────────────────────────


class TestReadLaneFor:
  async def test_is_live_for_anything_from_the_last_month_or_without_a_date(self) -> None:
    assert read_lane_for({"created_at": days_ago(3), "journal_entry_id": "je"}, NOW) == "live"
    assert read_lane_for({"created_at": days_ago(HISTORY_AGE_DAYS)}, NOW) == "live"
    assert read_lane_for({}, NOW) == "live"

  async def test_splits_older_documents_by_whether_a_voucher_holds_them(self) -> None:
    assert read_lane_for({"created_at": days_ago(31), "journal_entry_id": "je"}, NOW) == "history_tied"
    assert read_lane_for({"created_at": days_ago(400), "journal_entry_line_id": "jel"}, NOW) == "history_tied"
    assert read_lane_for({"created_at": days_ago(31), "journal_entry_id": None}, NOW) == "history_loose"


class TestIsActingType:
  async def test_is_every_agreement_registration_filing_decision_and_minutes_plus_the_corporate_records(self) -> None:
    for t in (
      "agreement.loan",
      "agreement.other",
      "registration.bolagsverket",
      "filing.bolagsverket",
      "decision.skatteverket",
      "minutes.agm",
      "share_subscription_list",
      "annual_report",
    ):
      assert is_acting_type(t) is True
    for t in ("receipt", "supplier_invoice", "bank_statement", "other", None):
      assert is_acting_type(t) is False


class TestReadPlanFor:
  async def test_reads_live_documents_as_before_the_model_inside_the_rollout_every_page(self) -> None:
    assert read_plan_for(lane="live", in_rollout=True, doc_type=None, pages_read=False) == ReadPlan(lane="live", allow_model=True, max_model_pages=None)
    assert read_plan_for(lane="live", in_rollout=False, doc_type=None, pages_read=False) == ReadPlan(lane="live", allow_model=False, max_model_pages=None)
    # Booked (on a verifikat), however new: the free text layer now, the model when someone opens it.
    tied = read_plan_for(lane="live", in_rollout=True, doc_type=None, pages_read=False, tied=True)
    assert tied == ReadPlan(lane="live", allow_model=False, max_model_pages=None)

  async def test_reads_voucher_tied_history_for_its_text_layer_only_once(self) -> None:
    assert read_plan_for(lane="history_tied", in_rollout=True, doc_type=None, pages_read=False) == ReadPlan(
      lane="history_tied", allow_model=False, max_model_pages=None, tier="extraction"
    )
    assert read_plan_for(lane="history_tied", in_rollout=True, doc_type="agreement.loan", pages_read=True) is None

  async def test_reads_loose_history_one_model_page_deep_then_in_full_only_for_an_acting_type(self) -> None:
    assert read_plan_for(lane="history_loose", in_rollout=True, doc_type=None, pages_read=False) == ReadPlan(
      lane="history_loose", allow_model=True, max_model_pages=1, tier="extraction"
    )
    assert read_plan_for(lane="history_loose", in_rollout=True, doc_type="agreement.rental", pages_read=True) == ReadPlan(
      lane="history_loose", allow_model=True, max_model_pages=None, tier="extraction"
    )
    assert read_plan_for(lane="history_loose", in_rollout=True, doc_type="receipt", pages_read=True) is None
    assert read_plan_for(lane="history_loose", in_rollout=True, doc_type=None, pages_read=True) is None


class TestNeedsReadOnDemand:
  async def test_is_true_for_never_read_gated_capped_or_unconfigured_reads_false_once_the_model_read_every_page(self) -> None:
    assert needs_read_on_demand({"pages_read_at": None, "read_error": None}) is True
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": "ai_gated"}) is True
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": "partial:budget"}) is True
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": "partial:ai_unconfigured"}) is True
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": None}) is False
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": "download_failed: gone"}) is False

  async def test_reads_again_what_an_earlier_reader_could_not_and_a_later_one_can_an_oversized_photo_a_heic_a_csv(self) -> None:
    oversized = "read_failed: 400 messages.0.content.0.image.source.base64: image exceeds 5 MB maximum: 6721660 bytes > 5242880 bytes"
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": oversized, "mime_type": "image/jpeg"}) is True
    too_wide = "read_failed: 400 messages.0.content.0.image.source.base64.data: At least one of the image dimensions exceed max allowed size: 8000 pixels"
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": too_wide, "mime_type": "image/png"}) is True
    # Only an image goes through the fitter; any other file with that refusal is not cured by it.
    pdf_refusal = "read_failed: 400 At least one of the image dimensions exceed max allowed size: 8000 pixels"
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": pdf_refusal, "mime_type": "application/pdf"}) is False
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": "unsupported_mime", "mime_type": "image/heic"}) is True
    undetected = "read_failed: unsupported input: unrecognized file content: name the format explicitly"
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": undetected, "mime_type": "text/csv"}) is True
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": "unsupported_mime", "mime_type": "application/zip"}) is False
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": "read_failed: Invalid PDF structure.", "mime_type": "application/pdf"}) is False

  async def test_leaves_a_detection_failure_alone_where_the_reader_still_detects_and_a_csv_that_failed_for_another_reason(self) -> None:
    undetected = "read_failed: unsupported input: unrecognized file content: name the format explicitly"
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": undetected, "mime_type": "application/octet-stream"}) is False
    assert needs_read_on_demand({"pages_read_at": "x", "read_error": "read_failed: invalid CSV: unequal row lengths", "mime_type": "text/csv"}) is False

  async def test_port_reads_again_the_legacy_office_and_rtf_files_the_first_office_reader_stamped(self) -> None:
    for stamp in LEGACY_OFFICE_STAMPS:
      assert needs_read_on_demand({"pages_read_at": "x", "read_error": stamp, "mime_type": "application/msword"}) is True
    # The reader's own failures are final, as any other read failure.
    for failure in ("read_failed: office: the Word document is encrypted", "read_failed: office: unknown archive format"):
      assert needs_read_on_demand({"pages_read_at": "x", "read_error": failure, "mime_type": "application/msword"}) is False


class TestHistoryReaderTier:
  async def test_is_the_extraction_tier_unless_the_environment_moves_history_to_the_cheap_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ARKIV_HISTORY_READER_TIER", "")
    assert history_reader_tier() == "extraction"
    monkeypatch.setattr(settings, "ARKIV_HISTORY_READER_TIER", "cheap")
    assert history_reader_tier() == "cheap"
    plan = read_plan_for(lane="history_loose", in_rollout=True, doc_type=None, pages_read=False)
    assert plan is not None and plan.tier == "cheap"
    monkeypatch.setattr(settings, "ARKIV_HISTORY_READER_TIER", "nonsense")
    assert history_reader_tier() == "extraction"
    monkeypatch.setattr(settings, "ARKIV_HISTORY_READER_TIER", "")
    # Live documents never carry a tier: the extraction tier reads what arrived today.
    live = read_plan_for(lane="live", in_rollout=True, doc_type=None, pages_read=False)
    assert live is not None and live.tier is None


# ── text.test.ts ─────────────────────────────────────────────────────────────────────────────────────────────────


class TestHtmlToText:
  async def test_keeps_the_words_drops_scripts_styles_and_tags_and_keeps_line_breaks_between_blocks(self) -> None:
    html = "".join(
      [
        "<html><head><style>p{}</style><script>x()</script></head><body><h1>Faktura</h1><p>Belopp: <b>1 249</b> kr &amp; moms</p>",
        "<table><tr><td>A</td><td>B</td></tr></table></body></html>",
      ]
    )
    assert html_to_text(html) == "Faktura\nBelopp: 1 249 kr & moms\nA B"

  async def test_drops_script_and_style_bodies_and_comments_whatever_their_end_tags_look_like(self) -> None:
    html = '<p>Före</p><script type="x">a()</script ><SCRIPT>b()</SCRIPT\t\n foo><style>p{}</style ><!-- dold --!><p>Efter</p>'
    assert html_to_text(html) == "Före\nEfter"

  async def test_decodes_entities_once_including_swedish_letters_and_numeric_references(self) -> None:
    html = "<p>R&auml;ntan &amp;lt;5 %&amp;gt; &#246;kar&#x21;&nbsp;Sk&aring;ne &Ouml;l &unknown;</p>"
    assert html_to_text(html) == "Räntan &lt;5 %&gt; ökar! Skåne Öl &unknown;"

  async def test_reads_plain_text_as_one_page_and_refuses_empty_bodies(self) -> None:
    assert read_text_document(b"  ", "text/plain") == []
    page = read_text_document(b"Hej", "text/plain")[0]
    assert (page.page_no, page.reader, page.text) == (1, "text", "Hej")


_MAIL_READ = {
  "an Outlook invoice mail": "".join(
    [
      "Hej,\n\nBifogat finns faktura 2025-0042 för november.\n\nAtt betala: 12 500,00 kr inkl. moms. Förfallodag 2025-12-31.",
      "\n\nBankgiro 123-4567, OCR 20250042.\n\nMed vänliga hälsningar\n\nAnna Exempel\n\nExempel Leverantör AB",
    ]
  ),
  "a web shop receipt": "".join(
    [
      "Ditt kvitto från Exempelbutiken\n\nTack för ditt köp!\n\nOrdernummer: 100-2381\n\nKontorsstol Ergo & fotstöd 2 990,00 kr",
      "\n\nFrakt 49,00 kr\n\nTotalt 3 039,00 kr\n\nVarav moms 25 %: 607,80 kr",
    ]
  ),
  "a receipt forwarded from Gmail": "".join(
    [
      "---------- Forwarded message ---------\nFrån: Exempel Hosting <faktura@hosting.example>\nDate: tis 25 nov. 2025 kl 09:14",
      "\nSubject: Kvitto för betalning #48213\nTo: <ekonomi@foretaget.example>\n\nHej!\nVi har tagit emot din betalning på 1 249,00 kr",
      " för perioden 2025-11-01 till 2025-11-30.\nWebbhotell Bas: 999,00 kr\nDomän foretaget.example: 250,00 kr\nKortet slutar på 4242.",
      "\nDetta mejl kan inte besvaras.",
    ]
  ),
  "a page saved from a supplier portal": "".join(
    [
      "Faktura 7781\n\nExempel Leverantör AB\n\nFaktura 7781\n\nFakturadatum: 2025-11-03\nFörfallodag: 2025-12-03\n\nKonsulttimmar,",
      " 10 h 9 500,00\nMoms 25 % 2 375,00\n\nSumma att betala: 11 875,00 SEK\n\nBet.villkor 30 dagar netto. Dröjsmålsränta enligt",
      " räntelagen.\n\n<!-- generated 2025-11-03T08:00:00Z",
    ]
  ),
}


class TestHtmlToTextOnMailAsSendersWriteIt:
  @pytest.mark.parametrize(("name", "html"), MAIL_HTML_FIXTURES)
  async def test_reads_the_mail_as_before(self, name: str, html: str) -> None:
    assert html_to_text(html) == _MAIL_READ[name]

  # Each of these took seconds per 100 KB, searching the rest of the body again from every opening. The bound is
  # checked after each size, the smaller first, so a slow step fails here instead of hanging the run.
  @pytest.mark.parametrize(
    ("label", "unit"),
    [
      ("opening script tags without their >", "<script "),
      ("opening style tags without their >", "<style "),
      ("comments that never end", "<!--"),
      ("line breaks without their >", "<br "),
      ("tags without their >", "<"),
    ],
  )
  async def test_answers_at_once_for_a_body_made_of(self, label: str, unit: str) -> None:
    started = time.monotonic()
    for kb in (256, 1024):
      html_to_text(unit * ((kb * 1024) // len(unit)))
      assert time.monotonic() - started < 2


# ── html-markup.test.ts ──────────────────────────────────────────────────────────────────────────────────────────
# The expected texts are what each plain global regex gives for the same input.


def _rx(source: str) -> re.Pattern[str]:
  """A test pattern as JS wrote it with /i: ASCII case folding and an ASCII word boundary."""
  return re.compile(source, re.IGNORECASE | re.ASCII)


_TAG = _rx("<[^>]*>")


class TestReplaceUpToLastCloser:
  @pytest.mark.parametrize(("source", "expected"), [("a<b>c<d", "a c<d"), ("<<a>>", " >"), ("x < y > z <", "x   z <"), ("", ""), ("no tags", "no tags")])
  async def test_replaces_tags_as_the_global_regex_did(self, source: str, expected: str) -> None:
    assert replace_up_to_last_closer(source, _TAG, " ", ">") == expected

  async def test_replaces_non_empty_tags_comments_style_blocks_and_line_break_tags_as_their_patterns_did(self) -> None:
    non_empty = _rx("<[^>]+>")
    comment, comment_end = _rx("<!--[\\s\\S]*?--!?>"), _rx("--!?>")
    assert replace_up_to_last_closer("<>a<b>", non_empty, " ", ">") == "<>a "
    assert replace_up_to_last_closer("a<b", non_empty, " ", ">") == "a<b"
    assert replace_up_to_last_closer("a<!-- x -->b<!-- y --!>c<!-- z", comment, " ", comment_end) == "a b c<!-- z"
    assert replace_up_to_last_closer("<!-->x-->", comment, " ", comment_end) == " "
    style = _rx("<style[\\s\\S]*?<\\/style>")
    assert replace_up_to_last_closer("<STYLE>a</Style>b<style>c", style, " ", _rx("<\\/style>")) == " b<style>c"
    breaks = _rx("<br\\b[^>]*>|<\\/(?:p|div|li|tr|h[1-6]|table|section|article)\\s*>")
    assert replace_up_to_last_closer("a<br>b</p >c<br", breaks, "\n", ">") == "a\nb\nc<br"
    assert replace_up_to_last_closer("a<br/>b<hr class=\"x\">c<bra>d<br", _rx("<(br|hr)\\b[^>]*\\/?>"), "\n", ">") == "a\nb\nc<bra>d<br"

  # Each used to search the rest of the text again from every opening. The bound is checked after each size, the
  # smaller first, so a slow helper fails on 256 KB instead of taking minutes on 2 MB.
  @pytest.mark.parametrize(
    ("unit", "pattern", "closer"),
    [
      ("<", "<[^>]*>", ">"),
      ("<a", "<[^>]+>", ">"),
      ("<br ", "<(br|hr)\\b[^>]*\\/?>", ">"),
      ("<!--", "<!--[\\s\\S]*?--!?>", _rx("--!?>")),
      ("<style", "<style[\\s\\S]*?<\\/style>", _rx("<\\/style>")),
    ],
  )
  async def test_answers_at_once_for_up_to_2_mb_that_is_never_closed(self, unit: str, pattern: str, closer: Any) -> None:
    started = time.monotonic()
    for kb in (256, 2048):
      source = unit * ((kb * 1024) // len(unit))
      assert replace_up_to_last_closer(source, _rx(pattern), " ", closer) == source
      assert time.monotonic() - started < 1


class TestReplaceBlocks:
  async def test_replaces_each_block_up_to_the_first_end_tag_of_its_name_whatever_the_end_tag_holds(self) -> None:
    assert replace_blocks('<p>a</p><script>x</script ><SCRIPT type="m">y</SCRIPT\n>z', ["script"], "attributes", " ") == "<p>a</p>  z"

  async def test_keeps_a_block_that_nothing_closes_and_an_element_whose_name_only_starts_like_the_tag(self) -> None:
    assert replace_blocks("a<script>b", ["script"], "attributes", " ") == "a<script>b"
    assert replace_blocks("<script>a</script", ["script"], "attributes", " ") == "<script>a</script"
    assert replace_blocks("<scripts>a</script>", ["script"], "attributes", " ") == "<scripts>a</script>"

  async def test_with_several_names_replaces_the_leftmost_block_first_and_closes_each_with_spaces_only_before_its_gt(self) -> None:
    tags = ["script", "style", "head", "title"]
    assert replace_blocks("<head><title>T</title><style>s</style></head>body", tags, "spaces", " ") == " body"
    assert replace_blocks("<title>a</title x>b</title>c", tags, "spaces", " ") == " c"
    assert replace_blocks("<script>a<style>b</style>", tags, "spaces", " ") == "<script>a "
    assert replace_blocks("<HEAD>x</head>y<head>z", tags, "spaces", " ") == " y<head>z"

  @pytest.mark.parametrize(
    ("unit", "tags", "end"),
    [
      ("<script>", ["script"], "attributes"),
      ("<script ", ["script"], "attributes"),
      ("</script <script", ["script"], "attributes"),
      ("<head>", ["script", "style", "head", "title"], "spaces"),
      ("<script <style <head <title ", ["script", "style", "head", "title"], "spaces"),
    ],
  )
  async def test_answers_at_once_for_up_to_2_mb_that_is_never_closed(self, unit: str, tags: list[str], end: Any) -> None:
    started = time.monotonic()
    for kb in (256, 2048):
      source = unit * ((kb * 1024) // len(unit)) + ">"
      assert replace_blocks(source, tags, end, " ") == source
      assert time.monotonic() - started < 1

  async def test_port_folds_case_only_within_ascii_as_a_js_regex_without_u_does(self) -> None:
    # U+017F (long s) upper-cases to S and U+212A (Kelvin) lower-cases to k: Python's IGNORECASE alone matched both.
    assert replace_blocks("<\u017fcript>a</script>b", ["script"], "attributes", " ") == "<\u017fcript>a</script>b"
    assert replace_blocks("<script>a</\u017fcript>b", ["script"], "attributes", " ") == "<script>a</\u017fcript>b"


# ── vision.test.ts ───────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class FakeAi:
  result: Any = None
  calls: list[Any] = field(default_factory=list)

  async def extract_from_document(self, req: Any) -> Any:
    self.calls.append(req)
    return self.result


def ok(text_out: str) -> ExtractionOk:
  return ExtractionOk(text=text_out, model="m", usage=None)  # type: ignore[arg-type]


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> FakeAi:
  fake = FakeAi()
  monkeypatch.setattr(vision, "get_ai_service", lambda: fake)
  return fake


class TestIsReaderCommentary:
  async def test_drops_no_text_and_the_short_sentences_seen_in_prod(self) -> None:
    for t in (
      NO_TEXT,
      "The page is blank.",
      "The page appears to be blank or unreadable (no text content, only a graphic image with circles and a dot).",
      "I'm not able to transcribe this image as it contains a QR code rather than printed text.",
      "The image shows a pair of dark gray work pants with red accent details. There is no text.",
      "This page does not contain any accounting document text - it shows a photograph of a keyboard key.",
      "Sidan verkar vara tom.",
    ):
      assert is_reader_commentary(t) is True

  async def test_keeps_real_text_even_text_that_starts_like_a_sentence_about_the_document(self) -> None:
    assert is_reader_commentary("Kvitto\nBröd Salt Bageri AB\nTotalt | 291,14 kr") is False
    assert is_reader_commentary("This invoice is issued by Vercel Inc.\n" + "Line item | 20,00\n" * 30) is False


class TestTranscribeWithModel:
  async def test_returns_no_text_for_commentary_so_the_page_is_stored_as_unreadable_instead_of_as_a_sentence(self, ai: FakeAi) -> None:
    ai.result = ok("The page appears to be blank.")
    assert await transcribe_with_model(PdfDocument(data=b"x")) == VisionOk(text="")
    ai.result = ok(NO_TEXT)
    assert await read_image_with_model(b"x", "image/png") == ImageReadOk(pages=[])

  async def test_asks_for_no_text_in_the_system_prompt_and_passes_real_text_through(self, ai: FakeAi) -> None:
    ai.result = ok("  Faktura 107\nSumma 23 080 kr  ")
    assert await transcribe_with_model(PdfDocument(data=b"x")) == VisionOk(text="Faktura 107\nSumma 23 080 kr")
    assert NO_TEXT in ai.calls[0].system


# ── router.test.ts ───────────────────────────────────────────────────────────────────────────────────────────────

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def text_page(page_no: int, page_text: str) -> ReadPage:
  return ReadPage(page_no=page_no, text=page_text, reader="pdf_text", has_text_layer=True)


@dataclass
class Readers:
  """The router's readers, stood in for as the TS test's vi.mock did."""

  local: PdfReadResult | None = None
  transcribe: Any = None
  image_read: Any = None
  office_pages: list[ReadPage] = field(default_factory=list)
  office_calls: list[tuple[bytes, str | None]] = field(default_factory=list)
  fitted: list[Any] = field(default_factory=list)
  pdf_calls: int = 0
  splits: list[int] = field(default_factory=list)
  transcribe_calls: list[tuple[Any, Any]] = field(default_factory=list)
  image_calls: list[tuple[bytes, str, Any]] = field(default_factory=list)


@pytest.fixture
def readers(monkeypatch: pytest.MonkeyPatch) -> Readers:
  r = Readers()

  async def read_pdf_text_layer(_data: bytes) -> PdfReadResult:
    r.pdf_calls += 1
    assert r.local is not None
    return r.local

  async def extract_single_page_pdf(_data: bytes, page_no: int) -> bytes:
    r.splits.append(page_no)
    return b"%PDF-page"

  async def transcribe_with_model(document: Any, *, tier: Any = None) -> Any:
    r.transcribe_calls.append((document, tier))
    return await r.transcribe(document) if callable(r.transcribe) else r.transcribe

  async def read_image_with_model(data: bytes, media_type: str, *, tier: Any = None) -> Any:
    r.image_calls.append((data, media_type, tier))
    return r.image_read

  async def read_office_document(data: bytes, mime_type: str | None = None) -> list[ReadPage]:
    r.office_calls.append((data, mime_type))
    return r.office_pages

  async def fit_image_for_model(data: bytes, mime_type: str) -> Any:
    if r.fitted:
      return r.fitted.pop(0)
    return image.FittedImage(data=data, media_type=mime_type)  # type: ignore[arg-type]

  monkeypatch.setattr(pdf, "read_pdf_text_layer", read_pdf_text_layer)
  monkeypatch.setattr(pdf, "extract_single_page_pdf", extract_single_page_pdf)
  monkeypatch.setattr(vision, "transcribe_with_model", transcribe_with_model)
  monkeypatch.setattr(vision, "read_image_with_model", read_image_with_model)
  monkeypatch.setattr(office, "read_office_document", read_office_document)
  monkeypatch.setattr(image, "fit_image_for_model", fit_image_for_model)
  return r


def pages_of(out: Any) -> list[ReadPage]:
  assert isinstance(out, ReadOk)
  return out.pages


class TestReadDocumentBytes:
  async def test_reads_a_scanned_bundle_a_few_pages_at_a_time_and_returns_them_in_page_order(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[], pages_needing_vision=[1, 2, 3, 4], page_count=4)
    in_flight = 0
    peak = 0

    async def transcribe(document: PdfDocument) -> VisionOk:
      nonlocal in_flight, peak
      in_flight += 1
      peak = max(peak, in_flight)
      await anyio.sleep(0.005)
      in_flight -= 1
      return VisionOk(text=f"sida {document.file_name}")

    readers.transcribe = transcribe
    out = await router.read_document_bytes(b"%PDF-", "application/pdf", ReadOptions(allow_model=True))
    assert len(readers.transcribe_calls) == 4
    assert peak > 1
    assert isinstance(out, ReadOk) and out.page_count == 4
    assert [p.page_no for p in out.pages] == [1, 2, 3, 4]

  async def test_sends_no_more_pages_to_the_model_once_one_page_has_failed_the_reading_is_lost_either_way(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[], pages_needing_vision=list(range(1, 13)), page_count=12)

    async def transcribe(document: PdfDocument) -> VisionOk:
      await anyio.sleep(0.005)
      if document.file_name == "page-1.pdf":
        raise RuntimeError("503 Bedrock is unable to process your request.")
      return VisionOk(text="sida")

    readers.transcribe = transcribe
    with pytest.raises(RuntimeError, match="503 Bedrock"):
      await router.read_document_bytes(b"%PDF-", "application/pdf", ReadOptions(allow_model=True))
    # Let the pages already in flight end, and any worker that would have gone on take its next page.
    await anyio.sleep(0.03)
    # The three in flight when the first failed, never the nine behind them.
    assert len(readers.transcribe_calls) <= 3

  async def test_skips_structured_archives_and_unknown_types_without_reading(self, readers: Readers) -> None:
    assert await router.read_document_bytes(b"<x/>", "application/xml") == ReadSkipped(skipped="structured")
    assert await router.read_document_bytes(b"zzz", "application/zip") == ReadSkipped(skipped="unsupported_mime")
    assert await router.read_document_bytes(b"", "application/pdf") == ReadSkipped(skipped="empty")
    assert readers.pdf_calls == 0

  async def test_reads_a_text_pdf_locally_and_never_calls_the_model(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[text_page(1, "Hyra 19 300 kr")], pages_needing_vision=[], page_count=1)
    out = await router.read_document_bytes(b"%PDF-", "application/pdf")
    assert isinstance(out, ReadOk) and (out.reader, out.page_count) == ("pdf_text", 1)
    assert readers.transcribe_calls == []

  async def test_sends_only_the_scanned_pages_of_a_mixed_pdf_to_the_model_and_merges_in_page_order(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[text_page(1, "Skuldebrev"), text_page(3, "Villkor")], pages_needing_vision=[2], page_count=3)
    readers.transcribe = VisionOk(text="Underskrift")
    out = await router.read_document_bytes(b"%PDF-", "application/pdf")
    assert len(readers.transcribe_calls) == 1
    assert readers.splits == [2]
    assert [(p.page_no, p.reader) for p in pages_of(out)] == [(1, "pdf_text"), (2, "claude_vision"), (3, "pdf_text")]

  async def test_reads_a_picture_page_whole_with_the_model_and_keeps_its_text_layer_when_the_model_may_not(self, readers: Readers) -> None:
    local = PdfReadResult(
      pages=[text_page(1, "Shareholders Agreement"), text_page(2, "Schedule 1.2 - Cap Table")], pages_needing_vision=[], pages_with_images=[2], page_count=2
    )
    readers.local = local
    readers.transcribe = VisionOk(text="Schedule 1.2 - Cap Table\nAnna Exempel 60 000")
    read = await router.read_document_bytes(b"%PDF-", "application/pdf")
    assert readers.splits == [2]
    assert [(p.page_no, p.reader, p.text) for p in pages_of(read)] == [
      (1, "pdf_text", "Shareholders Agreement"),
      (2, "claude_vision", "Schedule 1.2 - Cap Table\nAnna Exempel 60 000"),
    ]

    readers.transcribe_calls.clear()
    gated = await router.read_document_bytes(b"%PDF-", "application/pdf", ReadOptions(allow_model=False))
    assert readers.transcribe_calls == []
    # Nothing is lost: the text layer stays, and the partial read is retried when the model may.
    assert isinstance(gated, ReadOk) and (gated.reader, gated.partial) == ("pdf_text", "ai_gated")
    assert [p.text for p in gated.pages] == ["Shareholders Agreement", "Schedule 1.2 - Cap Table"]

  async def test_stops_at_the_page_cap_and_says_so_keeping_what_it_read(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[], pages_needing_vision=[1, 2, 3], page_count=3)
    readers.transcribe = VisionOk(text="Sida")
    out = await router.read_document_bytes(b"%PDF-", "application/pdf", ReadOptions(allow_model=True, max_model_pages=1))
    assert len(readers.transcribe_calls) == 1
    assert isinstance(out, ReadOk) and (out.reader, out.page_count, out.partial) == ("claude_vision", 3, "budget")
    assert [p.page_no for p in out.pages] == [1]

  async def test_hands_the_tier_to_the_model_for_scanned_pages_and_photos(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[], pages_needing_vision=[1], page_count=1)
    readers.transcribe = VisionOk(text="Sida")
    await router.read_document_bytes(b"%PDF-", "application/pdf", ReadOptions(allow_model=True, tier="cheap"))
    document, tier = readers.transcribe_calls[0]
    assert isinstance(document, PdfDocument) and tier == "cheap"
    readers.image_read = ImageReadOk(pages=[ReadPage(page_no=1, text="Kvitto", reader="claude_vision", has_text_layer=False)])
    await router.read_document_bytes(b"img", "image/jpeg", ReadOptions(allow_model=True))
    assert readers.image_calls == [(b"img", "image/jpeg", None)]

  async def test_keeps_the_text_pages_when_the_model_is_unconfigured_for_the_scanned_ones(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[text_page(1, "Sida 1")], pages_needing_vision=[2], page_count=2)
    readers.transcribe = VisionSkipped(skipped="ai_unconfigured")
    out = await router.read_document_bytes(b"%PDF-", "application/pdf")
    assert len(pages_of(out)) == 1
    assert isinstance(out, ReadOk) and out.partial == "ai_unconfigured"

  async def test_reports_ai_unconfigured_for_a_fully_scanned_pdf_and_for_a_photo_when_no_model_is_configured(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[], pages_needing_vision=[1], page_count=1)
    readers.transcribe = VisionSkipped(skipped="ai_unconfigured")
    assert await router.read_document_bytes(b"%PDF-", "application/pdf") == ReadSkipped(skipped="ai_unconfigured")
    readers.image_read = VisionSkipped(skipped="ai_unconfigured")
    assert await router.read_document_bytes(b"jpg", "image/jpeg") == ReadSkipped(skipped="ai_unconfigured")

  async def test_reads_photos_with_the_model_and_office_files_locally(self, readers: Readers) -> None:
    readers.image_read = ImageReadOk(pages=[ReadPage(page_no=1, text="Kvitto 673 kr", reader="claude_vision", has_text_layer=False)])
    photo = await router.read_document_bytes(b"jpg", "image/jpeg")
    assert isinstance(photo, ReadOk) and photo.reader == "claude_vision"
    readers.office_pages = [ReadPage(page_no=1, text="# Avtal", reader="office", has_text_layer=True)]
    office_out = await router.read_document_bytes(b"PK", DOCX)
    assert isinstance(office_out, ReadOk) and office_out.reader == "office"
    assert len(readers.image_calls) == 1
    # The office reader gets the type: a CSV has no signature to detect it by.
    assert readers.office_calls == [(b"PK", DOCX)]

  async def test_hands_the_model_the_fitted_photo_and_skips_a_heic_the_build_cannot_decode(self, readers: Readers) -> None:
    fitted = b"small-jpeg"
    readers.fitted = [image.FittedImage(data=fitted, media_type="image/jpeg")]
    readers.image_read = ImageReadOk(pages=[ReadPage(page_no=1, text="Beslut", reader="claude_vision", has_text_layer=False)])
    out = await router.read_document_bytes(b"big-heic", "image/heic")
    assert isinstance(out, ReadOk) and out.reader == "claude_vision"
    assert readers.image_calls == [(fitted, "image/jpeg", None)]
    readers.fitted = [None]
    assert await router.read_document_bytes(b"big-heic", "image/heic") == ReadSkipped(skipped="unsupported_mime")
    assert len(readers.image_calls) == 1

  async def test_never_calls_the_model_when_the_company_is_outside_the_rollout_and_says_so(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[text_page(1, "Sida 1")], pages_needing_vision=[2], page_count=2)
    mixed = await router.read_document_bytes(b"%PDF-", "application/pdf", ReadOptions(allow_model=False))
    assert isinstance(mixed, ReadOk) and mixed.partial == "ai_gated"
    assert len(mixed.pages) == 1
    assert await router.read_document_bytes(b"jpg", "image/jpeg", ReadOptions(allow_model=False)) == ReadSkipped(skipped="ai_gated")
    assert readers.transcribe_calls == []
    assert readers.image_calls == []

  async def test_reads_html_mail_bodies_as_text_without_any_reader(self, readers: Readers) -> None:
    out = await router.read_document_bytes(b"<html><body><p>Faktura <b>1 249</b> kr</p></body></html>", "text/html")
    assert isinstance(out, ReadOk) and out.reader == "html"
    assert out.pages[0].text == "Faktura 1 249 kr"

  # Port cases: Promise.all rejected with the page's own error; the task group must not wrap it in an ExceptionGroup.

  async def test_port_a_page_the_model_fails_on_fails_the_read_with_its_own_error(self, readers: Readers) -> None:
    readers.local = PdfReadResult(pages=[text_page(1, "Sida 1")], pages_needing_vision=[2, 3], page_count=3)

    async def transcribe(document: PdfDocument) -> VisionOk:
      if document.file_name == "page-3.pdf":
        raise RuntimeError("image exceeds 5 MB maximum: 6721660 bytes > 5242880 bytes")
      await anyio.sleep(0.005)
      return VisionOk(text="Sida")

    readers.transcribe = transcribe
    with pytest.raises(RuntimeError, match=r"^image exceeds 5 MB maximum") as caught:
      await router.read_document_bytes(b"%PDF-", "application/pdf")
    assert type(caught.value) is RuntimeError

  async def test_port_a_reader_missing_inside_a_page_task_is_still_reader_unavailable(self, readers: Readers, monkeypatch: pytest.MonkeyPatch) -> None:
    readers.local = PdfReadResult(pages=[], pages_needing_vision=[1], page_count=1)

    async def extract_single_page_pdf(_data: bytes, _page_no: int) -> bytes:
      raise ReaderUnavailableError("pdf_text", "Cannot find native binding")

    monkeypatch.setattr(pdf, "extract_single_page_pdf", extract_single_page_pdf)
    with pytest.raises(ReaderUnavailableError, match="pdf_text: Cannot find native binding"):
      await router.read_document_bytes(b"%PDF-", "application/pdf")

  async def test_port_map_limit_keeps_the_order_and_raises_the_first_failure_unwrapped(self) -> None:
    async def double(n: int) -> int:
      await anyio.sleep(0.001 * (5 - n))
      return n * 2

    assert await router.map_limit([1, 2, 3, 4], 3, double) == [2, 4, 6, 8]

    async def fail(n: int) -> int:
      if n == 2:
        raise ValueError("invalid PDF structure")
      return n

    with pytest.raises(ValueError, match="^invalid PDF structure$"):
      await router.map_limit([1, 2, 3], 2, fail)


# ── image.test.ts ────────────────────────────────────────────────────────────────────────────────────────────────


def _encode(img: Image.Image, fmt: str, **kwargs: Any) -> bytes:
  out = io.BytesIO()
  img.save(out, format=fmt, **kwargs)
  return out.getvalue()


def _size(data: bytes) -> tuple[str | None, int, int]:
  with Image.open(io.BytesIO(data)) as img:
    return img.format, img.width, img.height


# The model API refuses an image with a side over 8000 px, whatever its size in bytes
# ("At least one of the image dimensions exceed max allowed size: 8000 pixels").
_MODEL_MAX_SIDE_PX = 8000


def _striped_png(width: int, height: int) -> bytes:
  """A receipt-like PNG: white with a dark line every 24 rows, so it compresses to a small file."""
  raw = bytearray(b"\xff" * (width * height))
  for y in range(0, height, 24):
    raw[y * width : (y + 1) * width] = b"\x1e" * width
  return _encode(Image.frombytes("L", (width, height), bytes(raw)), "PNG")


class TestFitImageForModel:
  async def test_leaves_a_small_image_as_it_is(self) -> None:
    small = _encode(Image.new("RGB", (40, 30), (0x88, 0x88, 0x88)), "JPEG")
    assert await image.fit_image_for_model(small, "image/jpeg") == image.FittedImage(data=small, media_type="image/jpeg")

  async def test_shrinks_an_oversized_photo_to_fit_inside_2000_px_as_a_jpeg(self) -> None:
    # Noise does not compress: a 4000 x 3000 PNG of it is well over the threshold, like a 12 MP photo.
    big = _encode(Image.frombytes("RGB", (4000, 3000), os.urandom(4000 * 3000 * 3)), "PNG", compress_level=0)
    assert len(big) > image.IMAGE_DOWNSCALE_THRESHOLD_BYTES
    out = await image.fit_image_for_model(big, "image/png")
    assert out is not None and out.media_type == "image/jpeg"
    fmt, width, height = _size(out.data)
    assert fmt == "JPEG"
    assert max(width, height) == image.IMAGE_MAX_DIMENSION
    assert len(out.data) < 5 * 1024 * 1024 * 0.75

  async def test_shrinks_a_long_receipt_strip_that_is_a_small_file_but_taller_than_the_model_takes(self) -> None:
    strip = _striped_png(600, 9000)
    assert len(strip) < image.IMAGE_DOWNSCALE_THRESHOLD_BYTES
    out = await image.fit_image_for_model(strip, "image/png")
    assert out is not None and out.media_type == "image/jpeg"
    _, width, height = _size(out.data)
    assert max(width, height) <= _MODEL_MAX_SIDE_PX
    # Fitted like every other photo, the aspect ratio kept: 600 x 9000 becomes 133 x 2000.
    assert height == image.IMAGE_MAX_DIMENSION
    assert width == round(600 * image.IMAGE_MAX_DIMENSION / 9000)

  async def test_shrinks_an_image_wider_than_the_model_takes_the_same_way(self) -> None:
    out = await image.fit_image_for_model(_striped_png(9000, 600), "image/png")
    assert out is not None
    assert _size(out.data) == ("JPEG", image.IMAGE_MAX_DIMENSION, round(600 * image.IMAGE_MAX_DIMENSION / 9000))

  async def test_fits_a_transparent_strip_onto_white_not_black(self) -> None:
    # A generated e-receipt: dark lines on a transparent background. JPEG has no alpha.
    width, height = 600, 9000
    strip = Image.new("RGBA", (width, height), (255, 255, 255, 0))
    for y in range(0, height, 24):
      strip.paste((0x1E, 0x1E, 0x1E, 0xFF), (0, y, width, y + 1))
    out = await image.fit_image_for_model(_encode(strip, "PNG"), "image/png")
    assert out is not None
    with Image.open(io.BytesIO(out.data)) as fitted:
      red = fitted.convert("RGB").getchannel("R")
      assert sum(red.getdata()) / (red.width * red.height) > 200

  async def test_sends_nothing_for_an_image_with_a_side_over_the_limit_that_cannot_be_fitted(self) -> None:
    # The model refuses it as it is, so the original is not sent: a cut-off file whose header still reads 9000 px wide.
    noise = bytes(((i * 2654435761) & 0xFFFFFFFF) >> 24 for i in range(9000 * 600 * 3))
    jpeg = _encode(Image.frombytes("RGB", (9000, 600), noise), "JPEG")
    cut = jpeg[: int(len(jpeg) * 0.6)]
    assert _size(cut)[1] == 9000
    assert await image.fit_image_for_model(cut, "image/jpeg") is None

  async def test_leaves_a_small_image_exactly_at_the_model_limit_as_it_is(self) -> None:
    tall = _striped_png(100, _MODEL_MAX_SIDE_PX)
    assert await image.fit_image_for_model(tall, "image/png") == image.FittedImage(data=tall, media_type="image/png")

  async def test_decodes_a_heic_phone_photo_to_jpeg_when_the_image_library_cannot(self) -> None:
    heic = receipt_image("heic")
    jpeg = await image.decode_heic_to_jpeg(heic)
    assert _size(jpeg) == ("JPEG", 64, 64)
    out = await image.fit_image_for_model(heic, "image/heic")
    assert out is not None and out.media_type == "image/jpeg"
    assert _size(out.data)[0] == "JPEG"

  async def test_gives_up_on_bytes_that_are_not_an_image_the_build_can_decode(self) -> None:
    junk = bytes([7]) * (image.IMAGE_DOWNSCALE_THRESHOLD_BYTES + 1)
    assert await image.fit_image_for_model(junk, "image/heic") is None
    out = await image.fit_image_for_model(junk, "image/jpeg")
    assert out is not None and out.media_type == "image/jpeg"
    assert len(out.data) == image.IMAGE_DOWNSCALE_THRESHOLD_BYTES + 1


# ── pdf.test.ts ──────────────────────────────────────────────────────────────────────────────────────────────────

# The TS test made its PDFs with pdf-lib on a 595 x 842 page; WeasyPrint makes them here on the same page size.
_PAGE_CSS = "@page { size: 595pt 842pt; margin: 62pt 72pt; } body { font-family: sans-serif; font-size: 12pt; margin: 0 } p { margin: 0 0 12pt }"
_PNG_1X1 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def make_pdf(pages: list[str]) -> bytes:
  body = '<div style="break-before: page"></div>'.join(f"<section>{p}</section>" for p in pages)
  return HTML(string=f"<html><head><style>{_PAGE_CSS}</style></head><body>{body}</body></html>").write_pdf()  # type: ignore[no-any-return]


def lines(*texts: str) -> str:
  return "".join(f"<p>{t}</p>" for t in texts)


class TestReadPdfTextLayer:
  async def test_reads_a_text_based_pdf_page_by_page_with_word_boxes_in_a_top_left_frame(self) -> None:
    out = await pdf.read_pdf_text_layer(make_pdf([lines("Hyresavtal Vasagatan 12", "Hyran ar 19 300 kr per manad"), lines("Uppsagningstid nio manader")]))
    assert out.page_count == 2
    assert out.pages_needing_vision == []
    assert [p.page_no for p in out.pages] == [1, 2]
    assert "19 300" in out.pages[0].text
    assert "Uppsagningstid" in out.pages[1].text
    # Text runs (a printed line), not single words.
    words = out.pages[0].words or []
    assert len(words) >= 2
    w = next(x for x in words if "Hyresavtal" in x.t)
    assert w.y0 > 0
    assert w.y0 < 120  # near the top of the page in a top-left frame
    assert w.x1 > w.x0
    assert out.pages[0].page_height == 842

  async def test_sends_a_page_without_a_text_layer_to_the_model_and_keeps_the_text_pages(self) -> None:
    data = make_pdf(
      [
        lines("Bilaga 1: inskannad sida följer"),
        '<div style="height: 10pt"></div>',  # a scan: nothing but (in real life) an image
        '<p style="margin-top: 700pt; text-align: center; font-size: 10pt">3</p>',  # a scan with a stamped page number
      ]
    )
    out = await pdf.read_pdf_text_layer(data)
    assert out.page_count == 3
    assert [p.page_no for p in out.pages] == [1]
    assert out.pages_needing_vision == [2, 3]

  async def test_marks_a_text_page_that_is_mostly_a_picture_for_the_model_and_leaves_a_text_page_with_a_logo_alone(self) -> None:
    png = f"data:image/png;base64,{_PNG_1X1}"
    table = f'<p>Schedule 1.2 - Cap Table</p><img src="{png}" style="width: 450pt; height: 400pt">'
    clauses = lines(*[f"Clause {i + 1}: the parties agree that the shares shall be held as set out below." for i in range(20)])
    prose = f'<img src="{png}" style="width: 20pt; height: 20pt">{clauses}'
    out = await pdf.read_pdf_text_layer(make_pdf([table, prose]))
    assert out.pages_needing_vision == []
    assert out.pages_with_images == [1]
    # Both pages keep their text layer until the model has read the picture page.
    assert [p.page_no for p in out.pages] == [1, 2]

  async def test_leaves_the_caller_its_bytes(self) -> None:
    data = make_pdf([lines("Avtal")])
    before = len(data)
    await pdf.read_pdf_text_layer(data)
    assert len(data) == before
    assert data[:5] == b"%PDF-"

  async def test_cuts_one_page_out_as_its_own_pdf(self) -> None:
    data = make_pdf([lines("forsta sidan i avtalet"), lines("andra sidan i avtalet"), lines("tredje sidan i avtalet")])
    single = await pdf.extract_single_page_pdf(data, 2)
    out = await pdf.read_pdf_text_layer(single)
    assert out.page_count == 1
    assert "andra" in out.pages[0].text


# ── reader-unavailable.test.ts ───────────────────────────────────────────────────────────────────────────────────


class TestNativeReaderLoaders:
  async def test_pdf_a_reader_that_cannot_be_loaded_is_reader_unavailable_and_the_next_call_tries_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[str] = []

    def fail(name: str) -> Any:
      attempts.append(name)
      raise ImportError("Cannot load module")

    monkeypatch.setattr(pdf, "_pdfium", None)
    monkeypatch.setattr(pdf, "_import_module", fail)
    with pytest.raises(ReaderUnavailableError):
      await pdf.read_pdf_text_layer(b"%PDF-1.4")
    # The failed load is not cached: a later call loads again (and names the reader that was missing).
    with pytest.raises(ReaderUnavailableError, match=r"^pdf_text: "):
      await pdf.read_pdf_text_layer(b"%PDF-1.4")
    assert attempts == ["pypdfium2", "pypdfium2"]

  async def test_office_the_same_for_the_office_readers(self, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_name: str) -> Any:
      raise ImportError("Cannot find native binding")

    monkeypatch.setattr(office, "_import_module", fail)
    with pytest.raises(ReaderUnavailableError):
      await office.read_office_document(b"x")


# ── The office readers (AnyDoc's replacement; no TS case read real files) ───────────────────────────────────────


class TestReadOfficeDocument:
  async def test_names_the_format_for_a_csv_which_has_no_signature_to_be_detected_by(self) -> None:
    pages = await office.read_office_document(b"Datum;Belopp\n2026-10-01;-125,50\n", "text/csv")
    assert pages == [ReadPage(page_no=1, text="| Datum | Belopp |\n| --- | --- |\n| 2026-10-01 | -125,50 |", reader="office", has_text_layer=True)]

  async def test_leaves_the_format_to_detection_for_files_that_carry_a_signature(self) -> None:
    # Named as a Word document, but read as what its bytes are: a ZIP package of no known format.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
      archive.writestr("a.txt", "x")
    with pytest.raises(ValueError, match="^office: unknown archive format$"):
      await office.read_office_document(buffer.getvalue(), DOCX)
    # A CSV declared as something else is detected, and refused, as before.
    with pytest.raises(ValueError, match="unrecognized file content"):
      await office.read_office_document(b"a;b\n1;2\n", DOCX)

  async def test_port_reads_a_csv_as_anydoc_does(self) -> None:
    """AnyDoc 0.2.4 at the pin, run on the same bytes: the delimiter is the one of , ; tab and | that splits the most
    rows alike (then into the most fields, then in that order), quoted fields keep theirs, a line break inside one
    becomes a space, a BOM and blank lines go, and bytes that are not UTF-8 are Windows-1252. Its header heuristics
    and Markdown escapes are AnyDoc's own (the module docstring): this port takes the first row as the header, as for
    a workbook."""

    async def read(data: bytes) -> str:
      found = await office.read_office_document(data, "text/csv")
      return found[0].text if found else ""

    assert await read(b"a,b,c\n1,2,3\n") == "| a | b | c |\n| --- | --- | --- |\n| 1 | 2 | 3 |"
    assert await read(b"a\tb\r\n1\t2\r\n") == "| a | b |\n| --- | --- |\n| 1 | 2 |"
    assert await read(b"a,b;c\n1,2;3\n") == "| a | b;c |\n| --- | --- |\n| 1 | 2;3 |"
    # A semicolon export with decimal-comma amounts: more commas than semicolons, and only the semicolon splits alike.
    assert await read(b"Belopp;Moms\n1,25;0,25\n2,50;0,50\n") == "| Belopp | Moms |\n| --- | --- |\n| 1,25 | 0,25 |\n| 2,50 | 0,50 |"
    assert await read(b"a;b\n1,5;2,5\n3,5;4\n") == "| a | b |\n| --- | --- |\n| 1,5 | 2,5 |\n| 3,5 | 4 |"
    assert await read(b"x,y\n1;2;3;4;5\n") == "| x,y |  |  |  |  |\n| --- | --- | --- | --- | --- |\n| 1 | 2 | 3 | 4 | 5 |"
    assert await read('\ufeffa;b\n\n"x\ny";"he said ""hi"""\n"1;5";2'.encode()) == '| a | b |\n| --- | --- |\n| x y | he said "hi" |\n| 1;5 | 2 |'
    assert await read(b"a;\xe5\n\x80;2\n") == "| a | \u00e5 |\n| --- | --- |\n| \u20ac | 2 |"
    assert await read(b"a;b;c\n1;2\n") == "| a | b | c |\n| --- | --- | --- |\n| 1 | 2 |  |"
    assert await read(b"a|b\n1|2\n") == "| a | b |\n| --- | --- |\n| 1 | 2 |"
    assert await read(b"  \n \n") == ""

  async def test_reads_a_word_document_and_a_workbook_into_markdown_and_refuses_a_csv(self) -> None:
    import docx
    import openpyxl

    word = docx.Document()
    word.add_heading("Avtal", 1)
    word.add_paragraph("Hyran är 19 300 kr")
    buffer = io.BytesIO()
    word.save(buffer)
    assert (await office.read_office_document(buffer.getvalue()))[0].text == "# Avtal\n\nHyran är 19 300 kr"

    book = openpyxl.Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["Konto", "Belopp"])
    sheet.append(["1930", 100])
    buffer = io.BytesIO()
    book.save(buffer)
    assert (await office.read_office_document(buffer.getvalue()))[0].text == f"## {sheet.title}\n\n| Konto | Belopp |\n| --- | --- |\n| 1930 | 100 |"

    # Without a type, AnyDoc tells the format from the bytes and CSV has none (the router passes text/csv). The refusal is an ordinary
    # error (the store stamps read_failed), not ReaderUnavailableError (which would leave it unread for every run).
    for data in (b"a;b\n1;2\n", b"a,b\n1,2\n", b'"a","b"\n"1","2"\n', "Hyran är 19 300 kr\n".encode()):
      with pytest.raises(Exception, match=r"^unsupported input: unrecognized file content: name the format explicitly$") as caught:
        await office.read_office_document(data)
      assert not isinstance(caught.value, ReaderUnavailableError)

  async def test_refuses_unrecognised_bytes_rather_than_storing_them(self) -> None:
    with pytest.raises(ValueError, match=r"^unsupported input: unrecognized file content: name the format explicitly$"):
      await office.read_office_document(b"\x00\x01garbage")
    with pytest.raises(ValueError, match=r"^unsupported input: "):
      await office.read_office_document(b"")

  # The legacy formats AnyDoc read: fixtures written by LibreOffice from a docx/xlsx/odp made in the test's own style
  # (fixtures/*.gz; the .ppt's thumbnail blanked so it compresses). LibreOffice writes .doc text uncompressed
  # (UTF-16); the compressed (cp1252) pieces are covered by the synthetic stream below.

  async def test_reads_a_word_97_document_and_its_table(self) -> None:
    assert (await office.read_office_document(fixture("avtal.doc")))[0].text == (
      "Avtal\n\nHyran är 19 300 kr för lokalen på Åsgatan\n\n| Konto | Belopp |\n| --- | --- |\n| 1930 | 100 |"
    )

  async def test_reads_an_excel_97_workbook_whole_numbers_and_dates_as_the_xlsx_reader_does(self) -> None:
    assert (await office.read_office_document(fixture("konton.xls")))[0].text == (
      "## Blad1\n\n| Konto | Belopp | Datum |\n| --- | --- | --- |\n| 1930 | 100 | 2026-09-17 00:00:00 |\n| Ö | 12.5 |  |"
    )

  async def test_reads_a_powerpoint_97_presentation_slide_by_slide(self) -> None:
    assert (await office.read_office_document(fixture("stamma.ppt")))[0].text == (
      "## Slide 1\n\nÅrsstämma 2026\nBeslut om utdelning\n\n## Slide 2\n\nStyrelsen föreslår 50 000 kr"
    )

  async def test_reads_rtf_without_its_font_colour_and_style_tables(self) -> None:
    assert (await office.read_office_document(fixture("avtal.rtf")))[0].text == (
      "Avtal\n\nHyran är 19 300 kr för lokalen på Åsgatan\n\n| Konto | Belopp |\n| --- | --- |\n| 1930 | 100 |"
    )

  async def test_reads_rtf_escapes_unicode_hidden_destinations_and_binary_data(self) -> None:
    rtf = (
      rb"{\rtf1\ansi\ansicpg1252{\fonttbl{\f0 Arial;}}{\*\generator Foo;}"
      + rb"Hyran \'e4r 19\~300 kr\par"
      + rb"{\uc1\u8364?}50 \{netto\} \\ {\pict\bin4 }}}}}\u-3913?ok\par"
      + rb"\pard\intbl Konto\cell Belopp\cell\row\pard Slut}"
    )
    assert (await office.read_office_document(rtf))[0].text == (
      "Hyran är 19\N{NO-BREAK SPACE}300 kr\n\n\N{EURO SIGN}50 {netto} \\ \uf0b7ok\n\n| Konto | Belopp |\n| --- | --- |\n\nSlut"
    )

  async def test_port_recognises_rtf_only_at_byte_0_as_anydoc_did(self) -> None:
    with pytest.raises(ValueError, match=r"^unsupported input: unrecognized file content: name the format explicitly$"):
      await office.read_office_document(b"  {\\rtf1 hi}")
    assert (await office.read_office_document(b"{\\rtf1 hi}"))[0].text == "hi"

  async def test_port_reads_a_pdf_that_reached_the_office_lane_from_its_text_layer(self) -> None:
    """Accounted routed by declared type or extension: a PDF named .docx reached AnyDoc, which read it."""
    data = make_pdf([lines("Hyresavtal Vasagatan 12"), lines("Hyran ar 19 300 kr per manad")])
    [page] = await office.read_office_document(data)
    assert (page.page_no, page.reader, page.has_text_layer, page.text) == (1, "office", True, "Hyresavtal Vasagatan 12\n\nHyran ar 19 300 kr per manad")

  async def test_port_refuses_a_pdf_with_pages_to_ocr_with_anydocs_needs_ocr_message(self) -> None:
    blank = make_pdf([lines("Hyresavtal Vasagatan 12"), "", lines("Uppsagningstid nio manader"), "", ""])
    with pytest.raises(office.NeedsOcrError, match=r"^pages 2, 4-5 of 5 need OCR$") as caught:
      await office.read_office_document(blank)
    assert (caught.value.code, caught.value.pages) == ("needsOcr", [2, 4, 5])
    # AnyDoc 0.2.4's other wordings, recorded against the package.
    assert office.needs_ocr_message([1], 1) == "page 1 of 1 needs OCR"
    assert office.needs_ocr_message([2], 2) == "page 2 of 2 needs OCR"
    assert office.needs_ocr_message([1, 2], 2) == "all 2 pages need OCR"
    assert office.needs_ocr_message([2, 3, 4], 4) == "pages 2-4 of 4 need OCR"
    assert office.needs_ocr_message([1, 2, 4, 5, 6], 7) == "pages 1-2, 4-6 of 7 need OCR"
    assert office.needs_ocr_message([2, 4, 6], 6) == "pages 2, 4, 6 of 6 need OCR"

  async def test_port_reads_an_epub_in_spine_order(self) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
      z.writestr("mimetype", "application/epub+zip")
      z.writestr(
        "META-INF/container.xml",
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
        + '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
      )
      z.writestr(
        "OEBPS/content.opf",
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>'
        + '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        + '<item id="c2" href="text/c2.xhtml" media-type="application/xhtml+xml"/>'
        + '</manifest><spine><itemref idref="c2"/><itemref idref="c1"/></spine></package>',
      )
      z.writestr("OEBPS/c1.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>Rubrik</h1><p>Epub <b>text</b> ett</p></body></html>')
      z.writestr("OEBPS/text/c2.xhtml", "<html><body><p>Andra kapitlet f&ouml;rst</p></body></html>")
    [page] = await office.read_office_document(buf.getvalue())
    assert page.text == "Andra kapitlet först\n\nRubrik\nEpub text ett"

  async def test_reads_compressed_word_pieces_and_keeps_only_a_fields_result(self) -> None:
    text = "Kvitto för hyra\rSida \x13 PAGE \x143\x15\r".encode("cp1252")
    word_document, table = word_streams(text)
    assert office._word_text_to_markdown(office._doc_text(word_document, table)) == "Kvitto för hyra\n\nSida 3"  # pyright: ignore[reportPrivateUsage]

  async def test_fails_a_broken_or_encrypted_legacy_file_as_a_read_failure_never_a_cured_one(self) -> None:
    for data, message in [
      (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64, ""),
      (word_streams(b"x\r", flags=0x0100)[0], "the Word document is encrypted"),
    ]:
      with pytest.raises(Exception) as caught:
        if message:
          office._doc_text(data, b"")  # pyright: ignore[reportPrivateUsage]
        else:
          await office.read_office_document(data)
      assert not isinstance(caught.value, ReaderUnavailableError)
      assert message in str(caught.value)
      assert f"read_failed: {caught.value}" not in LEGACY_OFFICE_STAMPS


def fixture(name: str) -> bytes:
  with open(os.path.join(os.path.dirname(__file__), "fixtures", f"{name}.gz"), "rb") as fh:
    return gzip.decompress(fh.read())


def word_streams(text: bytes, *, flags: int = 0) -> tuple[bytes, bytes]:
  """A minimal Word 97 WordDocument stream (the FIB with ccpText and the CLX pointer) holding `text` as one compressed
  piece at offset 1024, and its 0Table stream holding the piece table."""
  word = bytearray(1024 + len(text))
  struct.pack_into("<HH", word, 0, 0xA5EC, 0xC1)
  struct.pack_into("<H", word, 0x0A, flags)
  struct.pack_into("<H", word, 32, 14)  # csw
  struct.pack_into("<H", word, 62, 22)  # cslw
  struct.pack_into("<I", word, 64 + 3 * 4, len(text))  # ccpText
  struct.pack_into("<H", word, 152, 93)  # cbRgFcLcb
  word[1024:] = text
  plc = struct.pack("<II", 0, len(text)) + struct.pack("<HIH", 0, (1024 * 2) | 0x40000000, 0)
  table = b"\x02" + struct.pack("<I", len(plc)) + plc
  struct.pack_into("<II", word, 154 + 33 * 8, 0, len(table))  # fcClx, lcbClx
  return bytes(word), table
