"""Ports of the invoice inbox's pure lib tests (purchasing.api.03): resend-inbound.test.ts at f55bc8614 (29 cases),
html-mail.test.ts at f55bc8614 (23), fallback-kontering.test.ts (6) and slice-pdf.test.ts (7). pdf-lib becomes pypdfium2, as in
upload_and_extract; the backend the AWS keys selected is the OpenRouter key here (native PDF reading)."""

import io
import time
from collections.abc import Iterator
from datetime import UTC, datetime

import pypdfium2 as pdfium
import pytest
from api.bookkeeping.document_content import validate_document_magic_bytes
from api.documents.upload_types import INBOX_UPLOAD_ACCEPT, INBOX_UPLOAD_TYPES, declared_document_type
from api.money import js_math_round
from api.settings import settings
from api.supplier_invoices.extract_invoice_fields import html_to_text
from api.supplier_invoices.fallback_kontering import build_fallback_kontering_lines
from api.supplier_invoices.resend_inbound import (
  MINUTE_CAP_REDELIVERY_WINDOW_MS,
  SharedInboxRecipient,
  SharedInboxTarget,
  extract_local_part_for_domain,
  extract_shared_recipients_for_domain,
  group_shared_recipients_by_inbox,
  is_mail_machinery_part,
  is_plain_text_part,
  kind_hint_from_tag,
  may_redeliver_over_minute_cap,
  resolve_kind_hint_for_tags,
  split_known_inbox_tags,
)
from api.supplier_invoices.upload_and_extract import (
  EMAIL_ALLOWED_MIME_TYPES,
  MAX_PAGES_FOR_AUTO_EXTRACT,
  MAX_PAGES_FOR_AUTO_EXTRACT_NATIVE,
  UPLOAD_ALLOWED_MIME_TYPES,
  ensure_html_document,
  max_pages_for_auto_extract,
  sanitise_filename,
  sanitise_mime,
  slice_pdf_for_extraction,
)
from api.tests.fixtures.mail_html import MAIL_HTML_FIXTURES
from api.tests.platform.ai_fakes import clean_ai_settings

R = SharedInboxRecipient

# ── resend-inbound.test.ts ────────────────────────────────────────────────────────────────────────────────────────


class TestMayRedeliverOverMinuteCap:
  NOW = datetime(2026, 11, 10, 13, 20, 30, tzinfo=UTC).timestamp() * 1000

  def test_hands_back_a_mail_inside_the_first_hour_where_resend_retries_at_5_s_5_min_and_30_min(self) -> None:
    assert may_redeliver_over_minute_cap("2026-11-10T13:20:10Z", self.NOW) is True
    assert may_redeliver_over_minute_cap("2026-11-10T12:50:30Z", self.NOW) is True

  def test_drops_a_mail_still_over_the_cap_after_that_window_as_a_flood(self) -> None:
    an_hour_ago = datetime.fromtimestamp((self.NOW - MINUTE_CAP_REDELIVERY_WINDOW_MS) / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    assert may_redeliver_over_minute_cap(an_hour_ago, self.NOW) is False
    assert may_redeliver_over_minute_cap("2026-11-10T10:00:00Z", self.NOW) is False

  def test_treats_a_missing_or_unreadable_receive_time_as_too_old_so_the_mail_ends_in_a_record(self) -> None:
    assert may_redeliver_over_minute_cap(None, self.NOW) is False
    assert may_redeliver_over_minute_cap("not a date", self.NOW) is False


class TestIsPlainTextPart:
  def test_reads_text_plain_with_or_without_parameters_and_in_any_case(self) -> None:
    for content_type in ("text/plain", "text/plain; charset=utf-8", "Text/Plain"):
      assert is_plain_text_part(content_type) is True

  def test_leaves_every_other_type_alone(self) -> None:
    for content_type in ("text/html", "application/pdf", None):
      assert is_plain_text_part(content_type) is False


class TestIsMailMachineryPart:
  def test_reads_invites_mail_signatures_contact_cards_and_delivery_reports_with_parameters_and_in_any_case(self) -> None:
    for content_type in (
      "text/calendar",
      "Text/Calendar; method=REQUEST; charset=UTF-8",
      "application/ics",
      'application/pkcs7-signature; name="smime.p7s"',
      "application/pgp-signature",
      "text/vcard",
      "message/delivery-status",
    ):
      assert is_mail_machinery_part(content_type) is True, content_type

  def test_leaves_anything_that_can_be_a_document_in_a_format_the_inbox_takes_or_not(self) -> None:
    for content_type in (
      "application/pdf",
      "image/jpeg",
      "image/png",
      "image/gif",
      "image/tiff",
      "text/html",
      "text/plain",
      "application/zip",
      "application/xml",
      "application/octet-stream",
      "message/rfc822",
      None,
    ):
      assert is_mail_machinery_part(content_type) is False, content_type


class TestExtractLocalPartForDomain:
  def test_returns_the_local_part_when_a_recipient_matches_the_domain(self) -> None:
    assert extract_local_part_for_domain(["acme-ab-x7f2@arcim.io", "billing@acme.se"], "arcim.io") == R("acme-ab-x7f2", None)

  def test_lowercases_the_local_part_and_matches_domain_case_insensitively(self) -> None:
    assert extract_local_part_for_domain(["ACME-AB-X7F2@ARCIM.IO"], "arcim.io") == R("acme-ab-x7f2", None)

  def test_splits_a_plus_address_into_local_part_and_tag(self) -> None:
    assert extract_local_part_for_domain(["acme-ab-x7f2+lev@arcim.io"], "arcim.io") == R("acme-ab-x7f2", "lev")
    assert extract_local_part_for_domain(["acme-ab-x7f2+ver@arcim.io"], "arcim.io") == R("acme-ab-x7f2", "ver")

  def test_lowercases_the_tag_and_splits_at_the_first_plus_only(self) -> None:
    assert extract_local_part_for_domain(["Acme-AB-x7f2+LEV+extra@arcim.io"], "arcim.io") == R("acme-ab-x7f2", "lev+extra")

  def test_treats_an_empty_tag_as_no_tag(self) -> None:
    assert extract_local_part_for_domain(["acme-ab-x7f2+@arcim.io"], "arcim.io") == R("acme-ab-x7f2", None)

  def test_does_not_read_a_plus_in_a_foreign_domain_recipient(self) -> None:
    assert extract_local_part_for_domain(["x+lev@acme.se", "acme-ab-x7f2@arcim.io"], "arcim.io") == R("acme-ab-x7f2", None)

  def test_returns_null_when_no_recipient_matches(self) -> None:
    assert extract_local_part_for_domain(["billing@acme.se", "invoices@contoso.com"], "arcim.io") is None

  def test_returns_null_for_malformed_addresses(self) -> None:
    assert extract_local_part_for_domain(["not-an-email", "@arcim.io", "foo@"], "arcim.io") is None

  def test_returns_the_first_matching_recipient_when_multiple_match(self) -> None:
    result = extract_local_part_for_domain(["first-abcd@arcim.io", "second-efgh@arcim.io"], "arcim.io")
    assert result is not None
    assert result.local_part == "first-abcd"

  def test_trims_whitespace_inside_candidate_addresses(self) -> None:
    result = extract_local_part_for_domain(["  acme-xxx@arcim.io  "], "arcim.io")
    assert result is not None
    assert result.local_part == "acme-xxx"


class TestKindHintFromTag:
  def test_maps_the_two_documented_tags(self) -> None:
    assert kind_hint_from_tag("lev") == "supplier_invoice"
    assert kind_hint_from_tag("ver") == "receipt"

  def test_returns_null_for_unknown_empty_or_missing_tags(self) -> None:
    for tag in ("faktura", "lev+extra", "", None):
      assert kind_hint_from_tag(tag) is None


class TestExtractSharedRecipientsForDomain:
  def test_returns_every_shared_domain_recipient_in_order_with_its_tag(self) -> None:
    to = ["acme-ab-x7f2+lev@arcim.io", "billing@acme.se", "Acme-AB-x7f2+VER@arcim.io", "other-1234@arcim.io"]
    assert extract_shared_recipients_for_domain(to, "arcim.io") == [R("acme-ab-x7f2", "lev"), R("acme-ab-x7f2", "ver"), R("other-1234", None)]

  def test_collapses_the_same_address_listed_twice(self) -> None:
    assert extract_shared_recipients_for_domain(["acme-ab-x7f2+lev@arcim.io", "ACME-AB-X7F2+lev@arcim.io"], "arcim.io") == [R("acme-ab-x7f2", "lev")]

  def test_skips_foreign_domains_and_malformed_addresses(self) -> None:
    assert extract_shared_recipients_for_domain(["x+lev@acme.se", "not-an-email", "@arcim.io", "foo@"], "arcim.io") == []

  def test_keeps_extract_local_part_for_domain_as_the_first_entry(self) -> None:
    to = ["second-efgh+ver@arcim.io", "first-abcd@arcim.io"]
    assert extract_local_part_for_domain(to, "arcim.io") == extract_shared_recipients_for_domain(to, "arcim.io")[0]


class TestGroupSharedRecipientsByInbox:
  def test_groups_recipients_per_local_part_with_distinct_tags_in_first_seen_order(self) -> None:
    grouped = group_shared_recipients_by_inbox([R("acme", "lev"), R("other", None), R("acme", "ver"), R("acme", "lev")])
    assert grouped == [SharedInboxTarget("acme", ["lev", "ver"]), SharedInboxTarget("other", [])]


class TestResolveKindHintForTags:
  def test_maps_a_single_documented_tag(self) -> None:
    assert resolve_kind_hint_for_tags(["lev"]) == ("supplier_invoice", False)
    assert resolve_kind_hint_for_tags(["ver"]) == ("receipt", False)

  def test_returns_no_hint_and_no_conflict_for_unknown_or_missing_tags(self) -> None:
    assert resolve_kind_hint_for_tags([]) == (None, False)
    assert resolve_kind_hint_for_tags(["faktura"]) == (None, False)

  def test_ignores_unknown_tags_next_to_a_documented_one(self) -> None:
    assert resolve_kind_hint_for_tags(["faktura", "lev"]) == ("supplier_invoice", False)

  def test_resolves_lev_and_ver_on_one_mail_to_no_hint_flagged_as_a_conflict(self) -> None:
    assert resolve_kind_hint_for_tags(["lev", "ver"]) == (None, True)
    assert resolve_kind_hint_for_tags(["ver", "lev"]) == (None, True)


class TestSplitKnownInboxTags:
  def test_keeps_the_documented_tags_and_only_counts_the_rest(self) -> None:
    assert split_known_inbox_tags(["lev", "8501011234", "ver", "anna-svensson"]) == (["lev", "ver"], 2)
    assert split_known_inbox_tags([]) == ([], 0)


# ── html-mail.test.ts ─────────────────────────────────────────────────────────────────────────────────────────────


class TestEmailAllowedMimeTypes:
  def test_is_the_upload_set_plus_text_html_and_only_reachable_from_the_email_pipeline(self) -> None:
    for mime in UPLOAD_ALLOWED_MIME_TYPES:
      assert mime in EMAIL_ALLOWED_MIME_TYPES
    assert "text/html" in EMAIL_ALLOWED_MIME_TYPES
    # The manual upload surface must stay strict.
    assert "text/html" not in UPLOAD_ALLOWED_MIME_TYPES


class TestUploadAllowedMimeTypes:
  def test_is_the_list_the_inbox_pickers_offer_from_so_a_picker_never_offers_what_this_route_refuses(self) -> None:
    assert sorted(UPLOAD_ALLOWED_MIME_TYPES) == sorted(INBOX_UPLOAD_TYPES)
    for ext in INBOX_UPLOAD_ACCEPT.split(","):
      assert declared_document_type({"name": f"f{ext}", "type": ""}) in UPLOAD_ALLOWED_MIME_TYPES


class TestEnsureHtmlDocument:
  def test_wraps_a_fragment_shaped_mail_body_into_a_full_document(self) -> None:
    out = ensure_html_document("<div>Faktura 123</div>").decode()
    assert out.lower().startswith("<!doctype html")
    assert '<meta charset="utf-8">' in out
    assert "<div>Faktura 123</div>" in out

  def test_passes_a_full_document_through_unchanged(self) -> None:
    full = "<!DOCTYPE html>\n<html><body>Hej</body></html>"
    assert ensure_html_document(full).decode() == full
    rooted = "<html><body>Hej</body></html>"
    assert ensure_html_document(rooted).decode() == rooted

  def test_recognises_a_full_document_behind_leading_whitespace(self) -> None:
    full = "\n  <!doctype html><html></html>"
    assert ensure_html_document(full).decode() == full

  def test_skips_js_whitespace_only(self) -> None:
    # Python-only: JS's \\s takes U+2028 but not U+001C or U+0085 (expected values from Node).
    assert ensure_html_document("\ufeff\u2028<html></html>").decode() == "\ufeff\u2028<html></html>"
    for head in ("\x1c<html></html>", "\x85<html></html>"):
      assert ensure_html_document(head).decode().startswith("<!doctype html>\n<html>\n<head>")

  def test_produces_bytes_that_pass_the_document_service_magic_check(self) -> None:
    assert validate_document_magic_bytes(ensure_html_document("<td>999 kr</td>"), "text/html") is None

  def test_writes_a_lone_surrogate_as_the_replacement_character(self) -> None:
    # Python-only: TextEncoder writes U+FFFD (EF BF BD) for an unpaired half; a valid pair stays one character.
    out = ensure_html_document("\ud800<div>x</div>")
    assert b"\xef\xbf\xbd<div>x</div>" in out
    assert "\U0001f600".encode() in ensure_html_document("<p>\U0001f600</p>")


class TestSanitisers:
  def test_sanitise_filename_works_in_utf16_units_and_trims_as_js(self) -> None:
    # Python-only (expected values from Node): no u flag, so an astral character is two units, "__".
    assert sanitise_filename("\U0001f600.pdf", "x") == "__.pdf"
    assert sanitise_filename("\x1cx.pdf", "x") == "_x.pdf"
    assert sanitise_filename("a" * 199 + "\U0001f600", "x") == "a" * 199 + "_"

  def test_sanitise_mime_trims_as_js(self) -> None:
    assert sanitise_mime("\ufeffimage/png") == "image/png"
    assert sanitise_mime("\x1capplication/pdf") == "application/octet-stream"


class TestHtmlToText:
  def test_drops_script_style_head_blocks_and_comments(self) -> None:
    text = html_to_text(
      "<html><head><title>x</title><style>.a{color:red}</style></head><body><script>evil()</script><!-- hidden --><p>Faktura 42</p></body></html>"
    )
    assert text == "Faktura 42"

  def test_keeps_block_boundaries_as_newlines_so_labels_and_amounts_stay_separated(self) -> None:
    text = html_to_text("<table><tr><td>Att betala</td></tr><tr><td>1 234,56 kr</td></tr></table>")
    assert "Att betala" in text
    assert "1 234,56 kr" in text
    assert len(text.split("\n")) > 1

  def test_decodes_entities_ampersand_strictly_last(self) -> None:
    assert html_to_text("Moms &amp; frakt: 25&nbsp;kr") == "Moms & frakt: 25 kr"
    # Double-decoding would turn this into a real "<" instead of the literal.
    assert html_to_text("visar &amp;lt; som text") == "visar &lt; som text"
    assert html_to_text("&#8364;100 och &#x27;citat&#x27;") == "€100 och 'citat'"

  def test_caps_the_output_length(self) -> None:
    assert len(html_to_text(f"<p>{'a' * 80_000}</p>")) <= 50_000

  # Python-only: the TS regexes run with JS semantics (no u flag); expected values taken from Node.
  def test_decimal_entities_take_ascii_digits_only(self) -> None:
    assert html_to_text("a&#\u0666\u0665;b") == "a&#\u0666\u0665;b"

  def test_oversized_decimal_entity_becomes_a_space_like_node(self) -> None:
    assert html_to_text("a &#" + "1" * 5000 + "; b") == "a b"
    assert html_to_text("a&#" + "0" * 5000 + "65;b") == "aAb"
    assert html_to_text("a&#99999999;b") == "a b"

  def test_whitespace_is_js_whitespace(self) -> None:
    assert html_to_text("x\ufeff\ny") == "x\ny"
    assert html_to_text("x\x1c\ny") == "x\x1c\ny"
    assert html_to_text("\ufeffx\x85") == "x\x85"

  def test_case_folding_and_word_boundaries_are_ascii(self) -> None:
    assert html_to_text("<\u017fcript>evil()</\u017fcript>ok") == "evil() ok"
    assert html_to_text("&nb\u017fp;x") == "&nb\u017fp;x"
    assert html_to_text("<title\xe9>x</title>y") == "y"

  def test_the_cap_counts_utf16_code_units(self) -> None:
    assert html_to_text("\U0001f600\U0001f600", 3) == "\U0001f600\ud83d"


MAIL_READINGS = {
  "an Outlook invoice mail": [
    "Hej,",
    "Bifogat finns faktura 2025-0042 f&ouml;r november.",
    "Att betala: 12 500,00 kr inkl. moms. F&ouml;rfallodag 2025-12-31.",
    "Bankgiro 123-4567, OCR 20250042.",
    "Med v&auml;nliga h&auml;lsningar",
    "Anna Exempel",
    "Exempel Leverant&ouml;r AB",
  ],
  "a web shop receipt": [
    "Tack f&ouml;r ditt k&ouml;p!",
    "Ordernummer: 100-2381",
    "Kontorsstol Ergo & fotst&ouml;d 2\u00a0990,00 kr",
    "Frakt 49,00 kr",
    "Totalt 3\u00a0039,00 kr",
    "Varav moms 25 %: 607,80 kr",
  ],
  "a receipt forwarded from Gmail": [
    "---------- Forwarded message ---------",
    "Från: Exempel Hosting <faktura@hosting.example>",
    "Date: tis 25 nov. 2025 kl 09:14",
    "Subject: Kvitto för betalning #48213",
    "To: <ekonomi@foretaget.example>",
    "Hej!",
    "Vi har tagit emot din betalning på 1 249,00 kr för perioden 2025-11-01 till 2025-11-30.",
    "Webbhotell Bas: 999,00 kr",
    "Domän foretaget.example: 250,00 kr",
    "Kortet slutar på 4242.",
    "Detta mejl kan inte besvaras.",
  ],
  "a page saved from a supplier portal": [
    "Exempel Leverant&ouml;r AB",
    "Faktura 7781",
    "Fakturadatum: 2025-11-03",
    "Förfallodag: 2025-12-03",
    "Konsulttimmar, 10 h 9\u00a0500,00",
    "Moms 25 % 2 375,00",
    "Summa att betala: 11 875,00 SEK",
    "Bet.villkor 30 dagar netto. Dr&ouml;jsm&aring;lsr&auml;nta enligt r&auml;ntelagen.",
    "<!-- generated 2025-11-03T08:00:00Z",
  ],
}


class TestHtmlToTextOnMailAsSendersWriteIt:
  @pytest.mark.parametrize(("name", "html"), MAIL_HTML_FIXTURES, ids=[name for name, _ in MAIL_HTML_FIXTURES])
  def test_reads_the_mail_as_before(self, name: str, html: str) -> None:
    assert html_to_text(html) == "\n".join(MAIL_READINGS[name])

  def test_ends_a_comment_at_a_bang_closer_as_browsers_do_so_the_text_after_it_is_kept(self) -> None:
    assert html_to_text("<p>a</p><!-- x --!><p>b</p><!-- y -->") == "a\nb"

  # Each of these took seconds per 100 KB, searching the rest of the body again from every opening. The bound is
  # checked after each size, the smaller first, so a slow step fails here instead of hanging the run.
  @pytest.mark.parametrize(
    "unit",
    [
      pytest.param("<script ", id="opening script tags without their >"),
      pytest.param("<title ", id="opening title tags without their >"),
      pytest.param("<!--", id="comments that never end"),
      pytest.param("<br ", id="line breaks without their >"),
      pytest.param("<hr ", id="rules without their >"),
      pytest.param("<", id="tags without their >"),
      pytest.param("\u00a0", id="a run of no-break spaces"),
      pytest.param("\r", id="a run of carriage returns"),
    ],
  )
  def test_answers_at_once_for_a_body_of_unclosed_markup(self, unit: str) -> None:
    started = time.monotonic()
    for kb in (256, 1024):
      html_to_text(unit * (kb * 1024 // len(unit)))
      assert time.monotonic() - started < 2


# ── fallback-kontering.test.ts ────────────────────────────────────────────────────────────────────────────────────


def _line(account: str, debit: float, credit: float) -> dict[str, object]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "description": ""}


class TestBuildFallbackKonteringLines:
  def test_seeds_a_purchase_as_blank_cost_debit_against_a_settlement_credit(self) -> None:
    lines = build_fallback_kontering_lines({"amount": -216.39, "amount_sek": None, "currency": "SEK", "exchange_rate": None}, "1930")
    assert lines == [_line("", 216.39, 0), _line("1930", 0, 216.39)]

  def test_reverses_the_legs_when_money_came_in(self) -> None:
    lines = build_fallback_kontering_lines({"amount": 500, "amount_sek": None, "currency": "SEK", "exchange_rate": None}, "1930")
    assert lines == [_line("1930", 500, 0), _line("", 0, 500)]

  def test_uses_the_stored_sek_amount_for_a_foreign_row_not_the_foreign_figure(self) -> None:
    # A EUR invoice whose only kronor figure is the bank movement: 6.25 EUR must not be prefilled as 6,25 kr.
    lines = build_fallback_kontering_lines({"amount": -6.25, "amount_sek": -71.83, "currency": "EUR", "exchange_rate": 11.4928}, "1930")
    assert lines[0]["debit_amount"] == 71.83
    assert lines[1]["credit_amount"] == 71.83

  def test_returns_nothing_for_a_foreign_row_with_no_sek_value_and_no_rate(self) -> None:
    assert build_fallback_kontering_lines({"amount": -100, "amount_sek": None, "currency": "EUR", "exchange_rate": None}, "1930") == []

  def test_returns_nothing_for_a_zero_amount(self) -> None:
    assert build_fallback_kontering_lines({"amount": 0, "amount_sek": None, "currency": "SEK", "exchange_rate": None}, "1930") == []

  def test_rounds_to_whole_ore_and_stays_balanced(self) -> None:
    lines = build_fallback_kontering_lines({"amount": -10, "amount_sek": None, "currency": "USD", "exchange_rate": 9.4567}, "1932")
    debit = sum(float(line["debit_amount"]) for line in lines)
    credit = sum(float(line["credit_amount"]) for line in lines)
    assert debit == 94.57
    assert js_math_round((debit - credit) * 100) == 0
    assert lines[1]["account_number"] == "1932"


# ── slice-pdf.test.ts ─────────────────────────────────────────────────────────────────────────────────────────────


def make_pdf(page_count: int) -> bytes:
  """Pages with index-encoded widths (500 + i), so a case can assert exactly WHICH source pages survived."""
  pdf = pdfium.PdfDocument.new()
  try:
    for i in range(page_count):
      pdf.new_page(500 + i, 700).close()
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()
  finally:
    pdf.close()


def page_widths(buffer: bytes) -> list[int]:
  pdf = pdfium.PdfDocument(buffer)
  try:
    return [int(js_math_round(pdf[i].get_size()[0])) for i in range(len(pdf))]
  finally:
    pdf.close()


class TestSlicePdfForExtraction:
  def test_keeps_the_first_max_pages_minus_1_pages_plus_the_last_page(self) -> None:
    sliced = slice_pdf_for_extraction(make_pdf(10), 8)
    assert sliced is not None
    # Pages 0..6 plus page 9.
    assert page_widths(sliced) == [500, 501, 502, 503, 504, 505, 506, 509]

  def test_keeps_the_last_page_also_on_the_old_3_page_budget(self) -> None:
    sliced = slice_pdf_for_extraction(make_pdf(5), 3)
    assert sliced is not None
    assert page_widths(sliced) == [500, 501, 504]

  def test_copies_the_document_unchanged_when_it_fits_the_budget(self) -> None:
    sliced = slice_pdf_for_extraction(make_pdf(3), 8)
    assert sliced is not None
    assert page_widths(sliced) == [500, 501, 502]

  def test_returns_null_on_an_unparseable_buffer(self) -> None:
    assert slice_pdf_for_extraction(b"not a pdf", 8) is None


class TestMaxPagesForAutoExtract:
  @pytest.fixture(autouse=True)
  def _clean(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with clean_ai_settings(monkeypatch):
      yield

  def test_uses_the_higher_budget_when_the_backend_reads_pdfs_natively_claude(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-v1-example")
    assert max_pages_for_auto_extract() == MAX_PAGES_FOR_AUTO_EXTRACT_NATIVE

  def test_keeps_the_conservative_budget_on_a_rasterizing_openai_compatible_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai-compatible")
    monkeypatch.setattr(settings, "AI_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.setattr(settings, "AI_MODEL", "some-model")
    assert max_pages_for_auto_extract() == MAX_PAGES_FOR_AUTO_EXTRACT

  def test_follows_ai_pdf_mode_native_on_an_openai_compatible_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai-compatible")
    monkeypatch.setattr(settings, "AI_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.setattr(settings, "AI_MODEL", "some-model")
    monkeypatch.setattr(settings, "AI_PDF_MODE", "native")
    assert max_pages_for_auto_extract() == MAX_PAGES_FOR_AUTO_EXTRACT_NATIVE
