"""The voucher reference a provider attaches to an invoice, as written in the source system ("A329") (port of
src/lib/providers/source-voucher.ts, ported early by import_export.api.14 for the Fortnox mapper).

It is the only safe join key back to the verifikat the SIE import created for that booking: the importer renumbers per
series but keeps the source pair on journal_entries.source_voucher_series / source_voucher_number. Visma puts one string
on the invoice, Fortnox splits it. A reference that cannot be read with certainty is None, never a guess: a wrong link
attaches an invoice to somebody else's verifikat, and is räkenskapsinformation once written."""

from typing import Any, Final

from api.common.js_error import js_trim
from api.common.js_regex import js_re

type SourceVoucherRef = dict[str, Any]
"""{series, number}: the series in upper case, None when the source names none."""

_REFERENCE: Final = js_re(r"^(?:([A-Za-zÅÄÖåäö]{1,4})[\s-]*)?(\d{1,9})$")
_DIGITS: Final = js_re(r"^\d{1,9}$")


def _positive_integer(value: Any) -> int | None:
  if isinstance(value, bool) or not isinstance(value, int | float) or value != value // 1 or value <= 0:
    return None
  return int(value)


def parse_source_voucher_ref(value: Any) -> SourceVoucherRef | None:
  """parseSourceVoucherRef: "A329", "A 329", "A-329", "a329" and a bare "329" or 329."""
  if not isinstance(value, str):
    number = _positive_integer(value)
    return None if number is None else {"series": None, "number": number}
  match = _REFERENCE.search(js_trim(value))
  if match is None or int(match[2]) <= 0:
    return None
  return {"series": match[1].upper() if match[1] else None, "number": int(match[2])}


def source_voucher_from_parts(series: Any, number: Any) -> SourceVoucherRef | None:
  """sourceVoucherFromParts: Fortnox's split form. The series is optional; a number of 0 means "not booked"."""
  if isinstance(number, str):
    digits = js_trim(number)
    number = int(digits) if _DIGITS.search(digits) else None
  parsed = _positive_integer(number)
  if parsed is None:
    return None
  return {"series": (js_trim(series).upper() or None) if isinstance(series, str) else None, "number": parsed}
