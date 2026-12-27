"""Date ranges in the free text of an invoice (src/lib/bokslut/accruals/date-range-parser.ts).

Parses Swedish (and a few mixed Swedish/English) patterns out of descriptions and line items, so the periodisering
wizard can detect invoices whose service window crosses the fiscal-period boundary. Conservative on purpose: only a
text with BOTH a recognizable start and end date parses. Patterns (case-insensitive):

  1. ISO: "period: 2026-01-01 till 2027-12-31", "perioden 2026-01-01 - 2026-12-31"
  2. Swedish: "1 jan 2026 - 31 dec 2026", "jan 2026 till dec 2026" (whole months: the 1st to the last day)
  3. yyyy-mm: "2026-01 till 2027-12" (the 1st of the start month to the last day of the end month)

It reports the window only; the caller decides whether the end lies past the fiscal year.
"""

from calendar import monthrange
from dataclasses import dataclass

from api.common.js_regex import js_re

_SWEDISH_MONTHS = {
  "jan": 1,
  "januari": 1,
  "feb": 2,
  "februari": 2,
  "mar": 3,
  "mars": 3,
  "apr": 4,
  "april": 4,
  "maj": 5,
  "jun": 6,
  "juni": 6,
  "jul": 7,
  "juli": 7,
  "aug": 8,
  "augusti": 8,
  "sep": 9,
  "september": 9,
  "okt": 10,
  "oktober": 10,
  "nov": 11,
  "november": 11,
  "dec": 12,
  "december": 12,
}

# Between the two dates: a hyphen, en dash or em dash, "till", "t.o.m.".
_SEP = r"(?:\s*[-\u2013\u2014]\s*|\s+till\s+|\s+t\.?\s*o\.?\s*m\.?\s+)"
_ISO = r"(\d{4}-\d{2}-\d{2})"
_YM = r"(\d{4}-\d{2})"
_SWE_LONG = rf"(?:(\d{{1,2}})\s+)?({'|'.join(_SWEDISH_MONTHS)})\s+(\d{{4}})"

_ISO_RANGE = js_re(f"{_ISO}{_SEP}{_ISO}", "i")
_SWEDISH_RANGE = js_re(f"{_SWE_LONG}{_SEP}{_SWE_LONG}", "i")
# Guarded so a full ISO date is never read as a yyyy-mm.
_YEAR_MONTH_RANGE = js_re(rf"(?:^|[^\d-]){_YM}{_SEP}{_YM}(?![\d-])", "i")


@dataclass(frozen=True)
class ParsedDateRange:
  start_date: str
  end_date: str


def _days_in_month(year: int, month: int) -> int:
  """Leap years as `Date.UTC` counts them: the years 0-99 are 1900-1999."""
  return monthrange(year + 1900 if year <= 99 else year, month)[1]


def _iso(year: int, month: int, day: int) -> str:
  return f"{year}-{month:02d}-{day:02d}"


def _expand_year_month(year_month: str, *, last_day: bool) -> str | None:
  year, month = (int(part) for part in year_month.split("-"))
  if not 1 <= month <= 12:
    return None
  return _iso(year, month, _days_in_month(year, month) if last_day else 1)


def _expand_swedish_long(day: str | None, month_name: str, year_text: str, *, end_side: bool) -> str | None:
  """Without a day: the 1st on the start side, the last day of the month on the end side."""
  month = _SWEDISH_MONTHS[month_name]
  year = int(year_text)
  if day:
    return _iso(year, month, int(day)) if 1 <= int(day) <= _days_in_month(year, month) else None
  return _iso(year, month, _days_in_month(year, month) if end_side else 1)


def _is_valid_iso(value: str) -> bool:
  year, month, day = (int(part) for part in value.split("-"))
  return 1 <= month <= 12 and 1 <= day <= _days_in_month(year, month)


def parse_invoice_date_range(description: str | None) -> ParsedDateRange | None:
  """The service window a free text states, or None. A single date repeated is a point, not a range."""
  if not description:
    return None
  text = description.lower()

  if iso := _ISO_RANGE.search(text):
    start, end = iso.groups()
    if _is_valid_iso(start) and _is_valid_iso(end) and end > start:
      return ParsedDateRange(start, end)

  if swedish := _SWEDISH_RANGE.search(text):
    start_date = _expand_swedish_long(swedish[1], swedish[2], swedish[3], end_side=False)
    end_date = _expand_swedish_long(swedish[4], swedish[5], swedish[6], end_side=True)
    if start_date and end_date and end_date > start_date:
      return ParsedDateRange(start_date, end_date)

  if year_months := _YEAR_MONTH_RANGE.search(text):
    start_date = _expand_year_month(year_months[1], last_day=False)
    end_date = _expand_year_month(year_months[2], last_day=True)
    if start_date and end_date and end_date > start_date:
      return ParsedDateRange(start_date, end_date)

  return None
