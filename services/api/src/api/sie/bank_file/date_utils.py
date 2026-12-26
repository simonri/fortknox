"""Dates in import files as YYYY-MM-DD (port of src/lib/import/bank-file/date-utils.ts)."""

import calendar
import re

from api.common.zod import js_trim

_YEAR_FIRST = re.compile(r"([0-9]{4})(?:-([0-9]{2})-|/([0-9]{2})/|([0-9]{2}))([0-9]{2})")
_YEAR_LAST = re.compile(r"([0-9]{1,2})([./])([0-9]{1,2})\2([0-9]{4})")


def normalize_date(raw: str | None, hint: str | None = None) -> str | None:
  """normalizeDate: YYYY-MM-DD, YYYY/MM/DD, YYYYMMDD, D.M.YYYY or D/M/YYYY as YYYY-MM-DD, None for anything else or a day
  that does not exist. Slashes are day first unless `hint` is 'MM/DD/YYYY'."""
  value = js_trim(raw) if raw else ""
  if match := _YEAR_FIRST.fullmatch(value):
    year, month, day = int(match[1]), int(match[2] or match[3] or match[4]), int(match[5])
  elif match := _YEAR_LAST.fullmatch(value):
    day, month, year = int(match[1]), int(match[3]), int(match[4])
    if match[2] == "/" and hint == "MM/DD/YYYY":
      day, month = month, day
  else:
    return None
  if not (1900 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= calendar.monthrange(year, month)[1]):
    return None
  return f"{year}-{month:02}-{day:02}"
