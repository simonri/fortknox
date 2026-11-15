"""The pdf_text_strings test helper (port of Accounted's tests/pdf-text.ts) against the TS function's own output.

Accounted has no test of its own for the helper. The expected lists were recorded by running tests/pdf-text.ts
(types stripped) in Node 26 on these same bytes.
"""

import zlib

import pytest
from api.tests.fixtures.pdf_text import pdf_text_strings


def _obj(n: int, content: bytes, *, deflate: bool) -> bytes:
  data = zlib.compress(content) if deflate else content
  return b"%d 0 obj\n<< /Length %d >>\nstream\n" % (n, len(data)) + data + b"\nendstream\nendobj\n"


HEAD = b"%PDF-1.4\n"

CASES: dict[str, tuple[bytes, list[str]]] = {
  # A TJ array of a deflated content stream; the U+00A0 thousands separator comes back as a plain space.
  "deflated_tj": (HEAD + _obj(1, b"BT /F1 12 Tf [(Belopp) -250 (4\xa0684,00 kr)] TJ ET", deflate=True), ["Belopp4 684,00 kr"]),
  # Hex operands, escaped parens and backslash; an odd-length hex string drops its last nibble.
  "hex_and_escapes": (HEAD + _obj(1, b"BT <48656C6C6F> Tj (a\\(b\\)c\\\\d) Tj <414> Tj ET", deflate=True), ["Helloa(b)c\\dA"]),
  # A glyph Helvetica lacks survives as its unmapped control byte (issue #1982).
  "unmapped_glyph": (HEAD + _obj(1, b"BT (\x1f100) Tj ET", deflate=True), ["\x1f100"]),
  # One string per page stream, plain or deflated; a binary stream without BT/ET is skipped.
  "two_pages_plain_and_binary": (
    HEAD + _obj(1, b"BT (Sida 1) Tj ET", deflate=False) + _obj(2, b"\x00\x01<41>(x)", deflate=True) + _obj(3, b"q BT (Sida 2) Tj ET Q", deflate=True),
    ["Sida 1", "Sida 2"],
  ),
  "no_text_object": (HEAD + _obj(1, b"(not text) <41>", deflate=True), []),
  # JS's \b is ASCII: a Latin-1 letter before BT is not a word character.
  "word_boundary": (HEAD + _obj(1, b"\xe9BT (a) Tj ET", deflate=False), ["a"]),
  "bt_without_operands": (HEAD + _obj(1, b"BT /F1 12 Tf ET", deflate=True), []),
  # JS's `.` does not match \r, so `\` + CR ends no literal string.
  "crlf_stream_and_backslash_cr": (HEAD + b"1 0 obj\n<<>>\nstream\r\nBT (a\\\rb) Tj (c\\nd) Tj ET\nendstream\n", ["c\\nd"]),
  "unterminated": (HEAD + b"1 0 obj\nstream\nBT (a) Tj ET", []),
}


@pytest.mark.parametrize("name", list(CASES))
def test_pdf_text_strings_matches_the_ts_helper(name: str) -> None:
  pdf, expected = CASES[name]
  assert pdf_text_strings(pdf) == expected
