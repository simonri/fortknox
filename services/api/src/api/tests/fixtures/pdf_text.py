"""Text a rendered PDF actually carries, as one string per page content stream: the port of Accounted's
tests/pdf-text.ts (pdfTextStrings).

Standard-font text is written as WinAnsi bytes inside `[...] TJ` / `(...) Tj` operators. Inflating the streams and
decoding those operands byte for byte shows what a viewer will draw, which is the only way to prove a glyph made it
into the file: a character with no glyph in the font (U+2212 in Helvetica, Accounted issue #1982) survives as an
unmapped control byte and is drawn as nothing. Thousands separators come back as U+00A0 and are normalised to a plain
space so assertions can use "4 684".

This reads @react-pdf/renderer's output. WeasyPrint embeds subset fonts with CID-keyed hex strings, so for Fortknox's
own PDFs the text path is pypdfium2 (PLAN 4.6); this helper stays for operand-level checks on standard-font streams.

JS semantics kept: `\\b` is ASCII-only (re.ASCII), `.` in `\\\\.` stops at \\n and \\r as JS's does, and an odd-length
hex operand drops its last nibble as Buffer.from(hex, 'hex') does.
"""

import re
import zlib

_STREAM = re.compile(r"stream\r?\n")
_TEXT_OBJECT = re.compile(r"\bBT\b[\s\S]*\bET\b", re.ASCII)
_OPERAND = re.compile(r"<([0-9a-fA-F]+)>|\(((?:\\[^\n\r]|[^\\)])*)\)")
_ESCAPE = re.compile(r"\\([()\\])")


def _hex_latin1(digits: str) -> str:
  return bytes.fromhex(digits[: len(digits) - len(digits) % 2]).decode("latin-1")


def pdf_text_strings(pdf: bytes) -> list[str]:
  raw = pdf.decode("latin-1")
  out: list[str] = []
  for match in _STREAM.finditer(raw):
    start = match.end()
    end = raw.find("endstream", start)
    if end == -1:
      continue
    data = raw[start:end].encode("latin-1")
    try:
      content = zlib.decompress(data).decode("latin-1")
    except zlib.error:
      content = data.decode("latin-1")
    # Only page content streams carry text objects; embedded font programs and images are binary and would produce
    # false hex/paren matches.
    if not _TEXT_OBJECT.search(content):
      continue
    parts: list[str] = []
    for op in _OPERAND.finditer(content):
      if op.group(1) is not None:
        parts.append(_hex_latin1(op.group(1)))
      else:
        parts.append(_ESCAPE.sub(r"\1", op.group(2)))
    if parts:
      out.append("".join(parts).replace(" ", " "))
  return out
