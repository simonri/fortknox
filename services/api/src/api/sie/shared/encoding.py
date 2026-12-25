"""Encoding detection for Swedish import files (port of src/lib/import/shared/encoding.ts). Bank, customer, supplier and
opening-balance exports are UTF-8 or Windows-1252, now and then UTF-16 (Excel's "Unicode text")."""

import codecs
import re

from api.bookkeeping.charset_repair import has_mojibake_signature, reverse_mojibake

_REPLACEMENT = "\ufffd"
# How the UTF-8 bytes of å, ä, ö, Å, Ä and Ö read as single characters.
_GARBLED = ("Ã¥", "Ã¤", "Ã¶", "Ã\u0085", "Ã\u0084", "Ã\u0096")
_WINDOWS_1252 = {byte: bytes((byte,)).decode("cp1252") for byte in range(0x80, 0xA0) if byte not in (0x81, 0x8D, 0x8F, 0x90, 0x9D)}
_SEPARATOR_HINT = re.compile(r'"?sep=.?"?\s*', re.IGNORECASE)


def _windows_1252(data: bytes) -> str:
  """TextDecoder('windows-1252'): the five bytes the code page leaves undefined read as the same code point."""
  return data.decode("latin-1").translate(_WINDOWS_1252)


def has_encoding_issues(text: str) -> bool:
  """hasEncodingIssues: a replacement character, or Swedish letters read in the wrong encoding."""
  return _REPLACEMENT in text or any(pattern in text for pattern in _GARBLED)


def decode_file_content(data: bytes) -> str:
  """decodeFileContent: the file as text. A UTF-16 or UTF-8 byte order mark decides (and is dropped); without one UTF-8,
  and Windows-1252 where the UTF-8 reading breaks."""
  if data.startswith(codecs.BOM_UTF16_LE):
    return data[2:].decode("utf-16-le", "replace")
  if data.startswith(codecs.BOM_UTF16_BE):
    return data[2:].decode("utf-16-be", "replace")
  if data.startswith(codecs.BOM_UTF8):
    rest = data[3:]
    text = rest.decode("utf-8", "replace")
    return _windows_1252(rest) if _REPLACEMENT in text else text.removeprefix("\ufeff")
  text = data.decode("utf-8", "replace")
  return _windows_1252(data) if has_encoding_issues(text) else text


def decode_string_content(content: str) -> str:
  """decodeStringContent: text that was UTF-8 read as Windows-1252 ("MalmÃ¶"), read right. Text that is not a clean double
  encoding is returned unchanged rather than half-repaired."""
  if not has_mojibake_signature(content):
    return content
  repaired = reverse_mojibake(content)
  return content if repaired is None else repaired


def normalize_line_endings(content: str) -> str:
  return content.replace("\r\n", "\n").replace("\r", "\n")


def strip_bom(content: str) -> str:
  """stripBOM: also the mark whose bytes were read as Windows-1252."""
  if content.startswith("\ufeff"):
    return content[1:]
  return content.removeprefix("ï»¿")


def prepare_content(content: str) -> str:
  """prepareContent: the text a parser reads: no mark, \\n line endings, and without the `sep=;` line Excel puts first,
  which would hide the real header from the format detectors."""
  text = normalize_line_endings(strip_bom(decode_string_content(content)))
  first, _, rest = text.partition("\n")
  return rest if _SEPARATOR_HINT.fullmatch(first) else text
