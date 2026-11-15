"""ISO calendar dates (port of lib/invariants/iso-date.ts, ported early by platform.api.02).

`is_iso_date_shaped` is the shape check (2026-02-31 passes); `is_sane_date_string` also requires the date to exist
and its year to be 1900-2100, as date-fns parseISO + isValid + getFullYear did.
"""

import datetime as dt

from api.common.zod import compile_js_regex

ISO_DATE_RE = r"^\d{4}-\d{2}-\d{2}$"
ISO_DATE_MESSAGE = "Expected YYYY-MM-DD"
ISO_DATE_MESSAGE_SV = "Ogiltigt datumformat (YYYY-MM-DD)"
SANE_DATE_MESSAGE = "Invalid or out-of-range date (expected YYYY-MM-DD, year 1900-2100)"
SANE_DATE_MIN_YEAR = 1900
SANE_DATE_MAX_YEAR = 2100
_ISO_DATE = compile_js_regex(ISO_DATE_RE)


def is_iso_date_shaped(raw: str | None) -> bool:
  return isinstance(raw, str) and _ISO_DATE.search(raw) is not None


def is_sane_date_string(s: str) -> bool:
  if not is_iso_date_shaped(s):
    return False
  try:
    d = dt.date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
  except ValueError:
    return False
  return SANE_DATE_MIN_YEAR <= d.year <= SANE_DATE_MAX_YEAR
