"""Pure UTC arithmetic on `YYYY-MM-DD` strings; port of src/lib/dates/iso.ts.

Every helper here is deliberately UTC: accounting dates are calendar dates with no wall-clock component, and doing
the arithmetic at `T00:00:00Z` means no DST edge can shift a day. None of these is a substitute for a
Europe/Stockholm "today", which differs from `today_iso_utc()` around midnight Swedish time; use
`today_iso_stockholm()` for business dates.
"""

import math
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

_STOCKHOLM = ZoneInfo("Europe/Stockholm")
# ECMAScript's date-time string format, date part only: YYYY, ±YYYYYY (not -000000), then optional -MM and -DD.
_ISO_DATE = re.compile(r"([0-9]{4}|[+-][0-9]{6})(?:-([0-9]{2})(?:-([0-9]{2}))?)?")
# |time value| <= 8.64e15 ms, i.e. 1e8 days either side of the epoch.
_MAX_EPOCH_DAYS = 100_000_000


def _days_from_civil(year: int, month: int, day: int) -> int:
  """Days since 1970-01-01 of a proleptic Gregorian date (any year, day may run past the month's end)."""
  y = year - (month <= 2)
  era = y // 400
  yoe = y - era * 400
  doy = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + day - 1
  return era * 146097 + yoe * 365 + yoe // 4 - yoe // 100 + doy - 719468


def _civil_from_days(z: int) -> tuple[int, int, int]:
  z += 719468
  era = z // 146097
  doe = z - era * 146097
  yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
  doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
  mp = (5 * doy + 2) // 153
  day = doy - (153 * mp + 2) // 5 + 1
  month = mp + 3 if mp < 10 else mp - 9
  return yoe + era * 400 + (month <= 2), month, day


def _parse_utc_midnight(iso: str) -> int | None:
  """`new Date(iso + 'T00:00:00Z')` as days since the epoch, or None for an Invalid Date.

  V8 takes the ECMAScript date-time format: a 4-digit year 0000..9999 or an expanded ±YYYYYY year, and optional
  month and day; any day 01..31 in any month, an overflow rolling into the next month ('2026-02-30' is 2026-03-02).
  A month outside 01..12, a malformed string or a time value past ±8.64e15 ms is an Invalid Date.
  """
  match = _ISO_DATE.fullmatch(iso)
  if not match or match.group(1) == "-000000":
    return None
  year = int(match.group(1))
  month = int(match.group(2) or "1")
  day = int(match.group(3) or "1")
  if not 1 <= month <= 12 or not 1 <= day <= 31:
    return None
  days = _days_from_civil(year, month, day)
  return days if abs(days) <= _MAX_EPOCH_DAYS else None


def _iso_from_days(days: int) -> str:
  """`toISOString().slice(0, 10)` of a UTC midnight; RangeError (ValueError here) outside the time value range."""
  if abs(days) > _MAX_EPOCH_DAYS:
    raise ValueError("Invalid time value")
  year, month, day = _civil_from_days(days)
  if 0 <= year <= 9999:
    year_text = f"{year:04d}"
  else:
    year_text = f"{'-' if year < 0 else '+'}{abs(year):06d}"
  # slice(0, 10) of an expanded year ("+012026-01-05T...") keeps only "+012026-01", as the TS does.
  return f"{year_text}-{month:02d}-{day:02d}"[:10]


def add_days_iso(iso: str, days: int) -> str:
  """Add `days` to a `YYYY-MM-DD` string in pure UTC and return `YYYY-MM-DD`.

  An unparseable `iso`, or a result outside the Date range, raises ValueError where `toISOString()` throws.
  """
  start = _parse_utc_midnight(iso)
  if start is None:
    raise ValueError("Invalid time value")
  return _iso_from_days(start + days)


def days_between_iso(from_: str, to: str) -> int | float:
  """Whole days from `from_` to `to` (both `YYYY-MM-DD`); negative when `to` is earlier.

  Never raises: an unparseable date gives NaN (`float('nan')`), as the TS subtraction of two Invalid Dates does.
  """
  start = _parse_utc_midnight(from_)
  end = _parse_utc_midnight(to)
  if start is None or end is None:
    return math.nan
  return end - start


def to_iso_date(d: datetime) -> str:
  """The UTC calendar date of `d` as `YYYY-MM-DD` (a naive datetime is taken as UTC)."""
  if d.tzinfo is None:
    d = d.replace(tzinfo=UTC)
  return d.astimezone(UTC).date().isoformat()


def today_iso_utc() -> str:
  """Today's UTC calendar date as `YYYY-MM-DD`."""
  return datetime.now(UTC).date().isoformat()


def today_iso_stockholm(now: datetime | None = None) -> str:
  """Today's calendar date in Europe/Stockholm as `YYYY-MM-DD`.

  Business dates (order date, delivery date, invoice date) belong to the Swedish calendar day, not UTC: near
  midnight the UTC date is still yesterday, and a delivery date is also the Riksbanken rate anchor for
  foreign-currency invoices.
  """
  if now is None:
    now = datetime.now(UTC)
  elif now.tzinfo is None:
    now = now.replace(tzinfo=UTC)
  return now.astimezone(_STOCKHOLM).date().isoformat()


def stockholm_year_month(now: datetime | None = None) -> tuple[int, int]:
  """This year and month (1-12) on the Swedish calendar (lib/dates/iso.ts stockholmYearMonth at the f55bc8614 pin,
  ported early by platform.delta.03 for lib/api/schemas.ts)."""
  today = today_iso_stockholm(now)
  return int(today[0:4]), int(today[5:7])
