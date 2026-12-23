"""src/lib/invoices/voucher-label.ts (ported early by invoicing.delta.03): a verifikat named by its number, as a person
types it into the "Koppla till verifikat" search: "A17", "A-17", "A 17", "LÖ12", "SAVEQ4-12" or just "17". The picker
and the candidate routes read the same grammar.

The picker shows a voucher as `${series}-${number}`, so the hyphen form is the unambiguous one: a series that ends in a
digit ("SAVEQ4") can only be named with it. Without a separator the trailing digits are the number and the letters before
them the series. Without a series every series matches."""

import re
import unicodedata
from dataclasses import dataclass

from api.common.zod import js_trim

# \\s of an ECMAScript regex: the characters js_trim removes.
_JS_SPACE = r"\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_WITH_SEPARATOR = re.compile(rf"([^\W]+)[{_JS_SPACE}]*[-{_JS_SPACE}][{_JS_SPACE}]*([0-9]{{1,9}})")
_WITHOUT_SEPARATOR = re.compile(r"(\D*?)([0-9]{1,9})")


@dataclass(frozen=True, slots=True)
class VoucherNumber:
  """`series` is upper-cased, or None to match the number in every series."""

  series: str | None
  number: int


def _is_series(text: str, *, digits: bool) -> bool:
  """[\\p{L}_]*, with \\p{N} too for the separator form."""
  return all(c == "_" or unicodedata.category(c)[0] in ("LN" if digits else "L") for c in text)


def parse_voucher_number(text: str | None) -> VoucherNumber | None:
  """parseVoucherNumber."""
  trimmed = js_trim(text or "")
  if not trimmed:
    return None
  match = _WITH_SEPARATOR.fullmatch(trimmed)
  if match is None or not _is_series(match[1], digits=True):
    match = _WITHOUT_SEPARATOR.fullmatch(trimmed)
    if match is None or not _is_series(match[1], digits=False):
      return None
  number = int(match[2])
  if number <= 0:
    return None
  return VoucherNumber(series=match[1].upper() or None, number=number)


def voucher_number_matches(wanted: VoucherNumber, series: str | None, number: int | None) -> bool:
  """voucherNumberMatches: whether a voucher with this series and number is the one `wanted` names."""
  if number is None or number != wanted.number:
    return False
  return wanted.series is None or (series or "").upper() == wanted.series
