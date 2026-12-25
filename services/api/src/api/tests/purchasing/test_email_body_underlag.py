"""Port of src/extensions/general/invoice-inbox/__tests__/email-body-underlag.test.ts.

pdf-lib's reads of the rendered PDF become pypdfium2: page count, the info dictionary (Title, Keywords) and the
EmbeddedFiles name tree (WeasyPrint writes the originals there as file attachments).
"""

import re
import zlib
from typing import Any

import pypdfium2 as pdfium
import pytest
from api.bookkeeping.document_content import validate_document_magic_bytes
from api.supplier_invoices.email_body_underlag import (
  SIGNATURE_IMAGE_MAX_BYTES,
  SUBSTANTIVE_BODY_MIN_CHARS,
  build_email_body_underlag_model,
  content_ids_referenced_by_html,
  email_body_to_text,
  email_body_underlag_filename,
  is_signature_image,
  is_substantive_body,
  normalise_content_id,
  pdf_safe_text,
  render_email_body_underlag,
)

RECEIPT_HTML = """
<html><body>
<table>
<tr><td>Spotify Premium</td><td>119,00 kr</td></tr>
<tr><td>Moms 25%</td><td>23,80 kr</td></tr>
<tr><td><b>Totalt</b></td><td><b>119,00 kr</b></td></tr>
</table>
<p>Ordernummer: 4711-2026 &amp; tack för ditt köp!</p>
<img src="cid:logo@x" alt="">
</body></html>"""


def forwarded_text(body: str) -> str:
  header = "---------- Forwarded message ---------\nFrån: Spotify <no-reply@spotify.com>\nDate: tors 18 sep. 2026 kl 14:03\n"
  return header + f"Subject: Ditt kvitto\nTo: <anna@example.se>\n\n{body}"


class TestIsSignatureImage:
  base: dict[str, Any] = {"content_type": "image/png", "content_disposition": "inline", "content_id": "logo@x", "size": 12_000}

  def test_classifies_a_small_inline_image_as_a_signature_image(self) -> None:
    base = self.base
    assert is_signature_image(base) is True
    assert is_signature_image({**base, "content_type": "image/gif", "size": 43}) is True
    assert is_signature_image({**base, "content_disposition": 'INLINE; filename="image001.png"'}) is True
    assert is_signature_image({**base, "content_disposition": None}) is True

  def test_keeps_everything_that_may_be_a_receipt(self) -> None:
    base = self.base
    assert is_signature_image({**base, "content_disposition": "attachment"}) is False
    assert is_signature_image({**base, "content_type": "image/jpeg", "size": SIGNATURE_IMAGE_MAX_BYTES + 1}) is False
    assert is_signature_image({**base, "size": None}) is False
    without_size = {k: v for k, v in base.items() if k != "size"}
    assert is_signature_image(without_size) is False
    assert is_signature_image({**base, "content_type": "application/pdf", "size": 900}) is False
    assert is_signature_image({**base, "content_disposition": None, "content_id": None}) is False

  def test_classifies_an_image_the_body_embeds_as_inline_whatever_its_disposition_says(self) -> None:
    # Booking.com (MIME::Lite::HTML) marks the logos its HTML shows as attachments; the prod mail of 2026-10-28 had
    # three such parts.
    booking = {"content_type": "image/png", "content_disposition": "attachment", "content_id": "<dc40@MIME-Lite-HTML-1.25>", "size": 2_969}
    assert is_signature_image(booking) is False
    assert is_signature_image({**booking, "embedded": True}) is True
    assert is_signature_image({**booking, "embedded": False}) is False
    # Embedded is not a size exemption: a receipt screenshot pasted into the body stays a document.
    assert is_signature_image({**booking, "size": SIGNATURE_IMAGE_MAX_BYTES + 1, "embedded": True}) is False
    assert is_signature_image({**booking, "content_type": "application/pdf", "embedded": True}) is False


class TestContentIdsReferencedByHtml:
  def test_reads_the_cid_references_of_img_tags_and_css_in_the_form_normalise_content_id_gives(self) -> None:
    ids = content_ids_referenced_by_html("""<img src="cid:DC40@MIME-Lite-HTML-1.25"><img src='cid:pixel%40x'><td style="background:url(cid:bg@x)">""")
    assert ids == {"dc40@mime-lite-html-1.25", "pixel@x", "bg@x"}
    assert normalise_content_id("<dc40@MIME-Lite-HTML-1.25>") in ids
    assert normalise_content_id("pixel@x") in ids

  def test_finds_nothing_in_html_without_cid_references(self) -> None:
    assert content_ids_referenced_by_html('<img src="data:image/png;base64,iVBORw0KGgo=">') == set()
    assert content_ids_referenced_by_html(None) == set()
    # An empty reference never matches a part without a content id.
    assert normalise_content_id(None) not in content_ids_referenced_by_html('<img src="cid:<>">')

  def test_keeps_an_id_with_a_stray_percent_sign_as_it_is(self) -> None:
    assert normalise_content_id("<50%off@x>") == "50%off@x"
    # Python-only: nothing else of a malformed id is decoded either.
    assert normalise_content_id("50%off%40x") == "50%off%40x"
    # Python-only: bytes that are not UTF-8 throw in decodeURIComponent too, and nothing of the id is decoded then.
    assert normalise_content_id("a%FFb%40x") == "a%ffb%40x"


class TestEmailBodyToText:
  def test_flattens_the_html_part_when_there_is_no_text_part(self) -> None:
    text = email_body_to_text(RECEIPT_HTML, None)
    assert "Spotify Premium 119,00 kr" in text
    assert "Ordernummer: 4711-2026 & tack för ditt köp!" in text
    assert "<" not in text

  def test_prefers_the_senders_text_part_when_it_is_a_complete_rendering(self) -> None:
    text = email_body_to_text(RECEIPT_HTML, "Spotify Premium\t119,00 kr\r\nMoms 25%\t23,80 kr\r\nTotalt\t119,00 kr\r\nOrdernummer: 4711-2026")
    assert text.startswith("Spotify Premium")
    assert "\r" not in text

  def test_falls_back_to_the_html_part_when_the_text_part_is_a_stub(self) -> None:
    text = email_body_to_text(RECEIPT_HTML, "Din e-postklient stöder inte HTML.")
    assert "Spotify Premium 119,00 kr" in text

  def test_returns_an_empty_string_for_a_mail_without_a_body(self) -> None:
    assert email_body_to_text(None, None) == ""
    assert email_body_to_text("  ", " \n ") == ""
    assert email_body_to_text("<div><br></div>", None) == ""


class TestIsSubstantiveBody:
  def test_rejects_mail_client_notes_and_accepts_a_forwarded_receipt(self) -> None:
    assert is_substantive_body("Skickat från min iPhone") is False
    assert is_substantive_body("x" * (SUBSTANTIVE_BODY_MIN_CHARS - 1)) is False
    assert is_substantive_body(forwarded_text("Spotify Premium 119,00 kr\nTotalt 119,00 kr")) is True


class TestPdfSafeText:
  def test_keeps_swedish_text_and_the_winansi_punctuation_set(self) -> None:
    en_dash = chr(0x2013)
    em_dash = chr(0x2014)
    text = f"Räksmörgås 45,50 kr {en_dash} “citat” {em_dash} • 10 € … ©"
    assert pdf_safe_text(text) == text

  def test_maps_spaces_and_dashes_the_standard_fonts_lack_drops_invisibles_and_emoji_marks_the_rest(self) -> None:
    minus = chr(0x2212)
    nnbsp = chr(0x202F)
    zwsp = chr(0x200B)
    soft_hyphen = chr(0xAD)
    nb_hyphen = chr(0x2011)
    assert pdf_safe_text(f"{minus}1{nnbsp}250 kr") == "-1 250 kr"
    assert pdf_safe_text(f"Tack{zwsp} för{soft_hyphen} köpet \U0001f389 ✓") == "Tack för köpet  "
    assert pdf_safe_text(f"2026{nb_hyphen}09") == "2026-09"
    assert pdf_safe_text("Спасибо") == "???????"
    assert pdf_safe_text("a\tb\nc") == "a    b\nc"


MODEL_INPUT: dict[str, Any] = {
  "from": "Anna Andersson <anna@example.se>",
  "to": ["acme-ab-x7f2@arcim.io"],
  "subject": "Fwd: Ditt kvitto",
  "receivedAt": "2026-09-18T12:03:00Z",
  "messageId": "<msg-1@example.se>",
  "html": RECEIPT_HTML,
  "text": None,
}


class TestBuildEmailBodyUnderlagModel:
  def test_builds_the_header_block_and_the_body_lines_and_keeps_the_received_parts(self) -> None:
    model = build_email_body_underlag_model(MODEL_INPUT)
    assert model is not None
    assert model["from"] == "Anna Andersson <anna@example.se>"
    assert model["to"] == "acme-ab-x7f2@arcim.io"
    assert model["subject"] == "Fwd: Ditt kvitto"
    # Europe/Stockholm, CEST in September.
    assert model["receivedAt"] == "2026-09-18 14:03"
    assert model["messageId"] == "<msg-1@example.se>"
    assert "Spotify Premium 119,00 kr" in model["lines"]
    assert model["truncated"] is False
    assert [o["name"] for o in model["originals"]] == ["original.html"]
    assert model["originals"][0]["bytes"].decode("utf-8") == RECEIPT_HTML

  def test_embeds_both_parts_when_the_mail_had_both(self) -> None:
    model = build_email_body_underlag_model({**MODEL_INPUT, "text": "Ett textalternativ till samma kvitto"})
    assert model is not None
    assert [o["name"] for o in model["originals"]] == ["original.html", "original.txt"]

  def test_collapses_runs_of_blank_lines(self) -> None:
    model = build_email_body_underlag_model({**MODEL_INPUT, "html": None, "text": "Spotify Premium 119,00 kr\n\n\n\nTotalt 119,00 kr"})
    assert model is not None
    assert model["lines"] == ["Spotify Premium 119,00 kr", "", "Totalt 119,00 kr"]
    assert [o["name"] for o in model["originals"]] == ["original.txt"]

  def test_returns_none_for_a_mail_without_a_body(self) -> None:
    assert build_email_body_underlag_model({**MODEL_INPUT, "html": None, "text": "  "}) is None

  def test_applies_the_signature_image_rule_only_when_asked(self) -> None:
    note = {**MODEL_INPUT, "html": None, "text": "Skickat från min iPhone"}
    assert build_email_body_underlag_model(note) is not None
    assert build_email_body_underlag_model(note, require_substantive=True) is None
    forwarded = {**MODEL_INPUT, "text": forwarded_text("Totalt 119,00 kr")}
    assert build_email_body_underlag_model(forwarded, require_substantive=True) is not None

  def test_names_the_file_after_the_subject_with_a_safe_fallback(self) -> None:
    assert email_body_underlag_filename("Fwd: Ditt kvitto / september") == "mail-Fwd__Ditt_kvitto___september.pdf"
    assert email_body_underlag_filename(None) == "mail-meddelande.pdf"


def pdf_object_text(buffer: bytes) -> bytes:
  """The PDF's uncompressed bytes plus every Flate stream inflated: WeasyPrint packs dictionaries into object streams."""
  parts = [buffer]
  for match in re.finditer(rb"stream\r?\n", buffer):
    try:
      parts.append(zlib.decompressobj().decompress(buffer[match.end() :]))
    except zlib.error:
      continue
  return b"\n".join(parts)


RENDER_INPUT: dict[str, Any] = {
  **MODEL_INPUT,
  "text": forwarded_text("Spotify Premium 119,00 kr\nMoms 25% 23,80 kr\nTotalt 119,00 kr\nOrdernummer: 4711-2026"),
}


@pytest.mark.asyncio
class TestRenderEmailBodyUnderlag:
  async def test_produces_a_pdf_that_passes_the_archive_magic_check_with_the_original_parts_embedded(self) -> None:
    out = await render_email_body_underlag(RENDER_INPUT, generated_at="2026-09-20")
    assert out is not None
    assert out["type"] == "application/pdf"
    assert out["name"] == "mail-Fwd__Ditt_kvitto.pdf"
    assert validate_document_magic_bytes(out["buffer"], "application/pdf") is None

    pdf = pdfium.PdfDocument(out["buffer"])
    assert len(pdf) == 1
    metadata = pdf.get_metadata_dict()
    assert metadata["Title"] == "Fwd: Ditt kvitto"
    assert metadata["Subject"] == "E-postmeddelande sparat som underlag"
    assert metadata["Keywords"] == "<msg-1@example.se>"
    assert metadata["Creator"] == "Fortknox"
    assert metadata["Producer"] == "Fortknox"

    # The received parts sit in the catalog's EmbeddedFiles name tree, byte for byte: the archive holds the form
    # the mail arrived in.
    files = {pdf.get_attachment(i).get_name(): bytes(pdf.get_attachment(i).get_data()).decode("utf-8") for i in range(pdf.count_attachments())}
    assert list(files) == ["original.html", "original.txt"]
    assert files["original.html"] == RECEIPT_HTML
    assert files["original.txt"] == RENDER_INPUT["text"]

  async def test_links_the_embedded_originals_as_source_files(self) -> None:
    out = await render_email_body_underlag(RENDER_INPUT, generated_at="2026-09-20")
    assert out is not None
    objects = pdf_object_text(out["buffer"])
    filespecs = re.findall(rb"<</Type /Filespec[^\n]*", objects)
    assert len(filespecs) == 2
    assert all(b"/AFRelationship /Source" in filespec for filespec in filespecs)
    catalog = re.search(rb"<</Type /Catalog[^\n]*", objects)
    assert catalog is not None
    af = re.search(rb"/AF \[(\d+) 0 R (\d+) 0 R\]", catalog.group(0))
    names = re.search(rb"<</Names \[\(original\.html\) (\d+) 0 R \(original\.txt\) (\d+) 0 R\]>>", objects)
    assert af is not None and names is not None
    assert af.groups() == names.groups()

  async def test_renders_long_bodies_and_unbroken_tokens_without_failing(self) -> None:
    long_token = "https://example.se/receipt/" + "a" * 600
    body = "\n".join(f"Rad {i + 1}: artikel {i + 1} 12,50 kr" for i in range(400))
    out = await render_email_body_underlag({**RENDER_INPUT, "html": None, "text": f"{long_token}\n{body}"}, generated_at="2026-09-20")
    assert out is not None
    pdf = pdfium.PdfDocument(out["buffer"])
    assert len(pdf) > 1
    # The unbroken token wraps: no glyph runs past the page edge, where the archived rendering would lose it.
    for page in pdf:
      width = page.get_width()
      text = page.get_textpage()
      assert text.count_chars() > 0
      assert max(text.get_charbox(i)[2] for i in range(text.count_chars())) <= width

  async def test_keeps_an_explicit_empty_generated_at(self) -> None:
    out = await render_email_body_underlag(RENDER_INPUT, generated_at="")
    assert out is not None
    footer = pdfium.PdfDocument(out["buffer"])[0].get_textpage().get_text_range()
    assert re.search(r"Skapad\s+· Sida 1 av 1", footer)
    assert not re.search(r"Skapad \d", footer)

  async def test_returns_none_when_there_is_nothing_to_render(self) -> None:
    assert await render_email_body_underlag({**RENDER_INPUT, "html": None, "text": None}) is None
    # U+FEFF is whitespace to String.prototype.trim: a BOM-only body is no body.
    assert await render_email_body_underlag({**RENDER_INPUT, "html": None, "text": "\ufeff"}) is None
    note = {**RENDER_INPUT, "html": None, "text": "Skickat från min iPhone"}
    assert await render_email_body_underlag(note, require_substantive=True) is None
