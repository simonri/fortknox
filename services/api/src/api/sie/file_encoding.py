"""decodeFileContent and hasEncodingIssues of src/lib/import/shared/encoding.ts, ported early by invoicing.api.15 (the
Autogiro report upload); import_export.api.09 ports the rest of the file here."""

import codecs

# Windows-1252 as the Encoding Standard decodes it: the five bytes Python leaves undefined are their C1 controls.
_WINDOWS_1252 = {**{b: bytes([b]).decode("cp1252", "replace") for b in range(256)}, **{b: chr(b) for b in (0x81, 0x8D, 0x8F, 0x90, 0x9D)}}

_GARBLED = ("Ã¥", "Ã¤", "Ã¶", "Ã\u0085", "Ã\u0084", "Ã\u0096")


def _windows_1252(data: bytes) -> str:
  return "".join(_WINDOWS_1252[b] for b in data)


def has_encoding_issues(text: str) -> bool:
  """Whether a string shows garbled Swedish characters (UTF-8 read as Windows-1252, or a replacement character)."""
  return "\ufffd" in text or any(pattern in text for pattern in _GARBLED)


def decode_file_content(data: bytes) -> str:
  """File content decoded by its leading bytes: UTF-16 by its mark; after a UTF-8 mark the remainder as UTF-8, or as
  Windows-1252 when it is not UTF-8; without a mark UTF-8, or Windows-1252 when that shows encoding issues."""
  if data.startswith(codecs.BOM_UTF16_LE):
    return data[2:].decode("utf-16-le", "replace")
  if data.startswith(codecs.BOM_UTF16_BE):
    return data[2:].decode("utf-16-be", "replace")
  if data.startswith(codecs.BOM_UTF8):
    rest = data[3:].decode("utf-8", "replace")
    return rest if "\ufffd" not in rest else _windows_1252(data[3:])
  utf8 = data.decode("utf-8", "replace")
  return _windows_1252(data) if has_encoding_issues(utf8) else utf8
