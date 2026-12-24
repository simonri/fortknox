"""src/lib/invoices/autogiro/seal.ts (ported early by invoicing.api.15): Bankgirot's HMAC seal (förändringsskydd) for
files to and from Bankgirot.

Every file sent to Bankgirot must be tamper protected (Bg Autogiro Teknisk manual, november 2021, chapter 4). This module
implements the HMAC SHA-256 method; a bank whose upload signs the file itself needs no seal.

Source: Bankgirot, "Tamper protection with Bankgirot HMAC, Technical Specification" (mars 2014),
https://www.bankgirot.se/globalassets/dokument/tekniska-manualer/hmac_tamperprotection_technicalmanual_en.pdf

- The sealed file is a seal opening record (TK00: key date ÅÅMMDD and "HMAC"), the file's records, and a tamper protection
  record (TK99: key date, the key verification value KVV and the MAC).
- The MAC is HMAC-SHA256 with the 128-bit key, truncated to its first 128 bits (RFC 4868), over the records from TK00 up to
  but not including TK99, without line endings, after normalisation: 7-bit ASCII hex 20-7E as is, ÉÄÖÅÜéäöåü as hex 40, 5B,
  5C, 5D, 5E, 60, 7B, 7C, 7D, 7E, anything else as hex C3. Only the first 80 positions of TK00 count.
- The KVV is the MAC of the "standard file" 00000000 under the same key.

The key lets whoever holds it send debits on the company's bankgiro: it is a parameter here and never logged.
"""

import hashlib
import hmac
import re
from typing import Literal

from api.invoices.autogiro_records import LINE_END, RECORD_LENGTH, AutogiroFormatError, blank, record, split_records

_SWEDISH_CHARACTERS = dict(zip("ÉÄÖÅÜéäöåü", (0x40, 0x5B, 0x5C, 0x5D, 0x5E, 0x60, 0x7B, 0x7C, 0x7D, 0x7E), strict=True))

type SealCheck = Literal["ok", "not_sealed", "wrong_key", "tampered"]


def parse_seal_key(value: str) -> str:
  """A seal key as Bankgirot hands it out: 32 hexadecimal digits (128 bits), returned upper-case."""
  key = re.sub(r"\s", "", value).upper()
  if not re.fullmatch(r"[0-9A-F]{32}", key):
    raise AutogiroFormatError("Sigillnyckeln ska vara 32 hexadecimala tecken.", "sigillnyckel")
  return key


def normalise_for_seal(value: str) -> bytes:
  """The bytes the MAC is computed over: each character mapped to Bankgirot's normalised character set."""
  return bytes(_SWEDISH_CHARACTERS.get(ch, ord(ch) if 0x20 <= ord(ch) <= 0x7E else 0xC3) for ch in value)


def _mac(key: str, data: bytes) -> str:
  return hmac.new(bytes.fromhex(parse_seal_key(key)), data, hashlib.sha256).digest()[:16].hex().upper()


def _mac_of_records(key: str, records: list[str]) -> str:
  return _mac(key, b"".join(normalise_for_seal(r[:RECORD_LENGTH] if i == 0 else r) for i, r in enumerate(records)))


def key_verification_value(key: str) -> str:
  """The key verification value: the MAC of 00000000 under the key. Store it to check a re-entered key against."""
  return _mac(key, b"00000000")


def _key_date(iso: str) -> str:
  """YYYY-MM-DD as the seal's key date ÅÅMMDD."""
  m = re.fullmatch(r"[0-9]{2}([0-9]{2})-([0-9]{2})-([0-9]{2})", iso)
  if m is None:
    raise AutogiroFormatError("Sigilldatum är inget giltigt datum (ÅÅÅÅ-MM-DD).", "sigilldatum")
  return "".join(m.groups())


def seal_autogiro_file(content: str, key: str, sealed_on: str) -> str:
  """Seals a file to Bankgirot: puts TK00 before its records and TK99 after them. `content` is the unsealed file as the
  writer made it; the result ends every record with <CRLF>."""
  day = _key_date(sealed_on)
  records = [record(["00", day, "HMAC", blank(68)]), *(r.text for r in split_records(content))]
  protection = record(["99", day, key_verification_value(key), _mac_of_records(key, records), blank(8)])
  return "".join(r + LINE_END for r in [*records, protection])


def verify_autogiro_seal(content: str, key: str) -> SealCheck:
  """Checks a sealed file against a key. `wrong_key` when the file's KVV is not the key's (the file was sealed with another
  key), `tampered` when the KVV matches but the MAC does not (the content changed after sealing)."""
  records = [r.text for r in split_records(content)]
  if len(records) < 2 or not records[0].startswith("00") or records[0][8:12] != "HMAC" or not records[-1].startswith("99"):
    return "not_sealed"
  last = records[-1]
  if last[8:40].upper() != key_verification_value(key):
    return "wrong_key"
  expected = _mac_of_records(key, records[:-1])
  return "ok" if hmac.compare_digest(expected.encode(), last[40:72].upper().encode()) else "tampered"
