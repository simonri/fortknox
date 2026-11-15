"""Port of src/lib/api/__tests__/content-disposition.test.ts."""

import re

from api.common.content_disposition import content_disposition, content_disposition_filename
from starlette.responses import Response


def _usable_as_header(value: str) -> None:
  """undici's Headers refuses non-ByteString values; Starlette encodes header values as Latin-1."""
  Response(headers={"Content-Disposition": value})


class TestContentDisposition:
  def test_passes_a_plain_ascii_filename_through_unchanged_in_both_forms(self) -> None:
    assert content_disposition("inline", "kvitto.pdf") == "inline; filename=\"kvitto.pdf\"; filename*=UTF-8''kvitto.pdf"

  def test_supports_the_attachment_type(self) -> None:
    assert content_disposition("attachment", "report.pdf") == "attachment; filename=\"report.pdf\"; filename*=UTF-8''report.pdf"

  def test_produces_a_bytestring_safe_value_for_an_nfd_swedish_filename(self) -> None:
    # macOS/iOS NFD upload: base letter + combining diaeresis U+0308 (776).
    nfd = "kvitto förvaring.pdf"
    assert ord(nfd[9]) == 776

    header = content_disposition("inline", nfd)

    assert max(ord(c) for c in header) <= 255
    assert re.fullmatch(r"[\x20-\x7e]*", header)
    assert "filename*=UTF-8''kvitto%20f%C3%B6rvaring.pdf" in header
    assert 'filename="kvitto f_rvaring.pdf"' in header

  def test_is_stable_across_nfd_and_nfc_inputs_of_the_same_name(self) -> None:
    assert content_disposition("inline", "lön.pdf") == content_disposition("inline", "lön.pdf")

  def test_does_not_throw_when_used_as_a_header_value(self) -> None:
    _usable_as_header(content_disposition("inline", "lönespec_ågren.pdf"))

  def test_neutralizes_header_delimiters_and_crlf_injection(self) -> None:
    header = content_disposition("attachment", 'evil";\\\r\nSet-Cookie: x=y.pdf')
    assert "\r" not in header
    assert "\n" not in header
    assert 'filename="evil_____Set-Cookie: x=y.pdf"' in header
    assert "%22%3B%5C" in header
    assert "%0D%0A" in header

  def test_replaces_backslash_in_the_quoted_fallback(self) -> None:
    assert 'filename="a_b.pdf"' in content_disposition("inline", "a\\b.pdf")

  def test_percent_escapes_the_characters_encode_uri_component_leaves_bare(self) -> None:
    assert "filename*=UTF-8''a%21%27%28%29%2A.pdf" in content_disposition("inline", "a!'()*.pdf")

  def test_sanitizes_a_lone_high_surrogate_instead_of_throwing(self) -> None:
    header = content_disposition("attachment", "\ud800")
    assert header == "attachment; filename=\"_\"; filename*=UTF-8''%EF%BF%BD"
    _usable_as_header(header)

  def test_sanitizes_an_embedded_unpaired_surrogate_and_keeps_the_rest_of_the_name(self) -> None:
    header = content_disposition("inline", "a\ud800b")
    assert header == "inline; filename=\"a_b\"; filename*=UTF-8''a%EF%BF%BDb"
    _usable_as_header(header)

  def test_keeps_a_valid_surrogate_pair_emoji_working_unchanged(self) -> None:
    header = content_disposition("inline", "r\U0001f600.pdf")
    assert header == "inline; filename=\"r__.pdf\"; filename*=UTF-8''r%F0%9F%98%80.pdf"
    _usable_as_header(header)


class TestContentDispositionFilename:
  def test_prefers_and_decodes_the_utf8_filename(self) -> None:
    header = content_disposition("attachment", "Företag x Kund AB Faktura nr 2621 20260721.pdf")
    assert content_disposition_filename(header) == "Företag x Kund AB Faktura nr 2621 20260721.pdf"

  def test_falls_back_to_the_quoted_ascii_filename(self) -> None:
    assert content_disposition_filename('attachment; filename="faktura-2621.pdf"') == "faktura-2621.pdf"
    # A malformed extended form falls through to the quoted one, as decodeURIComponent throwing did.
    assert content_disposition_filename("attachment; filename=\"x.pdf\"; filename*=UTF-8''%E0%A4%A") == "x.pdf"

  def test_returns_none_for_a_missing_or_malformed_filename(self) -> None:
    assert content_disposition_filename(None) is None
    assert content_disposition_filename("attachment") is None
