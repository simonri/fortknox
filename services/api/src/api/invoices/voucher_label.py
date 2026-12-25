"""A verifikat named by its number, as a person types it into the "Koppla till verifikat" search: "A17", "A-17", "A 17",
"LÖ12", "SAVEQ4-12" or just "17" (port of src/lib/invoices/voucher-label.ts, ported early by purchasing.delta.03 for
the supplier invoice's voucher candidates).

The picker shows a voucher as `<series>-<number>`, so the hyphen form is the unambiguous one: a series that ends in a
digit ("SAVEQ4") can only be named with it. Without a separator the trailing digits are the number and the letters
before them the series. Without a series every series matches.
"""

import re
from typing import TypedDict

from api.common.zod import js_trim


class VoucherNumber(TypedDict):
  series: str | None
  """Upper-cased, or None to match the number in every series."""
  number: int


_WITH_SEPARATOR = re.compile(r"([^\W]+)\s*[-\s]\s*([0-9]{1,9})")
_WITHOUT_SEPARATOR = re.compile(r"([^\W\d]*)([0-9]{1,9})")


def parse_voucher_number(value: str | None) -> VoucherNumber | None:
  trimmed = js_trim(value or "")
  match = _WITH_SEPARATOR.fullmatch(trimmed)
  if match is None:
    match = _WITHOUT_SEPARATOR.fullmatch(trimmed)
    # [^\W\d] also takes numerals that are not decimal digits ("²", "½"); the series here is letters and "_" only.
    if match is None or not all(char.isalpha() or char == "_" for char in match[1]):
      return None
  number = int(match[2])
  if number <= 0:
    return None
  return {"series": match[1].upper() or None, "number": number}


def voucher_number_matches(wanted: VoucherNumber, series: str | None, number: int | None) -> bool:
  """Whether a voucher with this series and number is the one `wanted` names."""
  if number is None or number != wanted["number"]:
    return False
  return wanted["series"] is None or (series or "").upper() == wanted["series"]
