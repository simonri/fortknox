"""The encoding of an SIE file (detectEncoding and decodeBuffer of src/lib/import/sie-parser.ts, ported early by
import_export.api.05 for the SIE the providers export; import_export.api.11 ports the parser).

`#FORMAT PC8` says nothing: almost every system writes it whatever it encodes in (Fortnox, Bokio and Dooer export UTF-8
under it). The bytes decide."""

from typing import Final, Literal

from api.sie.shared.encoding import windows_1252

type SieEncoding = Literal["cp437", "utf8", "windows1252"]

_CP437: Final = dict(zip(range(0x80, 0xA0), "ÇüéâäàåçêëèïîìÄÅÉæÆôöòûùÿÖÜø£Ø×ƒ", strict=True))
_WINDOWS_1252_SWEDISH: Final = frozenset("åäöÅÄÖ".encode("cp1252"))
_UTF8_SWEDISH_SECOND: Final = frozenset(char.encode()[1] for char in "ÄÅÖäåöé")
_ENCODINGS: Final[tuple[SieEncoding, ...]] = ("utf8", "windows1252", "cp437")


def detect_sie_encoding(data: bytes) -> SieEncoding:
  """By the Swedish letters of the whole file, which often sit only deep in the voucher texts: CP437 has them in
  0x80-0x9F, Windows-1252 in 0xC0-0xFF, UTF-8 as pairs starting with 0xC3."""
  if data.startswith(b"\xef\xbb\xbf"):
    return "utf8"
  cp437 = utf8 = windows = 0
  at = 0
  while at < len(data):
    byte = data[at]
    # First, so that a pair's second byte is not counted as a CP437 letter (0x84 is ä there).
    if byte == 0xC3 and at + 1 < len(data) and data[at + 1] in _UTF8_SWEDISH_SECOND:
      utf8 += 1
      at += 2
      continue
    cp437 += byte in _CP437
    windows += byte in _WINDOWS_1252_SWEDISH
    at += 1
  if utf8 > cp437 and utf8 > windows:
    return "utf8"
  if cp437 > windows:
    return "cp437"
  return "windows1252" if windows else "utf8"


def _decode(data: bytes, encoding: SieEncoding) -> str:
  if encoding == "utf8":
    return data.removeprefix(b"\xef\xbb\xbf").decode("utf-8", "replace")
  if encoding == "windows1252":
    return windows_1252(data)
  return "".join(_CP437.get(byte) or chr(byte) for byte in data)


def _is_utf8(data: bytes) -> bool:
  try:
    data.decode("utf-8")
  except UnicodeDecodeError:
    return False
  return True


def decode_sie(data: bytes, encoding: SieEncoding) -> str:
  """The file as text. When `encoding` leaves U+FFFD, the first of the others that does not is used, unless the file is
  valid UTF-8: then its exporter wrote the U+FFFD, and Windows-1252 would only show it as "ï¿½"."""
  text = _decode(data, encoding)
  if "\ufffd" not in text or (encoding == "utf8" and _is_utf8(data)):
    return text
  others = (_decode(data, other) for other in _ENCODINGS if other != encoding)
  return next((other for other in others if "\ufffd" not in other), text)
