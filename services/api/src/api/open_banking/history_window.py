"""Day arithmetic for the transactions history window (port of src/extensions/general/enable-banking/lib/history-window.ts).

date_from .. date_to, both YYYY-MM-DD, evaluated in UTC. Shared by api_client (the narrowing ladder) and the sync
(recording the widest window a bank has accepted for an account, issue #2202).

`new Date(`${value}T00:00:00Z`)` is reproduced as V8 parses it: a four-digit or signed six-digit year, a month 01-12
and a day 01-31, where a day past the month's end rolls into the next month (2026-02-30 is 2026-03-02) and anything
else is NaN (pinned by tests/parity/banking/history_window).
"""

import re

DAY_MS = 24 * 60 * 60 * 1000

# YYYY, YYYY-MM or YYYY-MM-DD (ES date-time string format, with the expanded ±YYYYYY year), as `${value}T00:00:00Z`.
_ISO_DAY = re.compile(r"(?P<year>\d{4}|[+-]\d{6})(?:-(?P<month>\d{2})(?:-(?P<day>\d{2}))?)?", re.ASCII)
_MAX_TIME_MS = 8.64e15


def _days_from_civil(year: int, month: int, day: int) -> int:
  """Days since 1970-01-01 of a proleptic Gregorian date (Howard Hinnant's algorithm; any year, day may overflow)."""
  year -= month <= 2
  era = year // 400  # floor division: the C version's negative-year adjustment is built in
  yoe = year - era * 400
  doy = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + day - 1
  doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
  return era * 146097 + doe - 719468


def parse_utc_day(value: str | None) -> float | None:
  """`new Date(`${value}T00:00:00Z`).getTime()`, None when missing or NaN."""
  if not value:
    return None
  match = _ISO_DAY.fullmatch(value)
  if match is None:
    return None
  raw_year = match["year"]
  if raw_year == "-000000":
    return None
  year = int(raw_year)
  month = int(match["month"] or "1")
  day = int(match["day"] or "1")
  if not 1 <= month <= 12 or not 1 <= day <= 31:
    return None
  ms = float(_days_from_civil(year, month, day) * DAY_MS)
  return ms if abs(ms) <= _MAX_TIME_MS else None


def _civil_from_days(days: int) -> tuple[int, int, int]:
  """The inverse of _days_from_civil."""
  days += 719468
  era = days // 146097
  doe = days - era * 146097
  yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
  doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
  mp = (5 * doy + 2) // 153
  day = doy - (153 * mp + 2) // 5 + 1
  month = mp + (3 if mp < 10 else -9)
  return yoe + era * 400 + (month <= 2), month, day


def iso_day(ms: float) -> str:
  """`new Date(ms).toISOString().split('T')[0]`: a four-digit year inside 0000-9999, else a signed six-digit one."""
  year, month, day = _civil_from_days(int(ms // DAY_MS))
  shown = f"{year:04d}" if 0 <= year <= 9999 else f"{'+' if year > 0 else '-'}{abs(year):06d}"
  return f"{shown}-{month:02d}-{day:02d}"


def history_window_days(date_from: str | None, date_to: str | None) -> int | None:
  """Whole days from date_from to date_to. None when either end is missing or unparseable, or when the window is
  negative: callers treat None as "no width known", never as 0."""
  start = parse_utc_day(date_from)
  end = parse_utc_day(date_to)
  if start is None or end is None:
    return None
  days = round((end - start) / DAY_MS)  # whole-day difference: exact, so banker's rounding never applies
  return days if days >= 0 else None


def date_from_days_before(date_to: str | None, days: int) -> str | None:
  """The YYYY-MM-DD that lies `days` days before date_to; None when date_to is unparseable."""
  end = parse_utc_day(date_to)
  if end is None:
    return None
  return iso_day(end - days * DAY_MS)
