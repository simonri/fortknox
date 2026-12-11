"""Pure UTC arithmetic on `YYYY-MM-DD` strings; port of src/lib/dates/iso.ts.

Every arithmetic helper here is deliberately UTC: accounting dates are calendar dates with no wall-clock component, and
doing the arithmetic at `T00:00:00Z` means no DST edge can shift a day. "Today" is the exception: it is the Swedish
calendar day, `today_iso_stockholm()`, and this month and year are `stockholm_year_month()`. The UTC date lags it by
one between midnight and 01:00/02:00 Stockholm time, so there is no other "today" here. In SQL the same day is
public.stockholm_today().
"""

import math
import re
from datetime import UTC, datetime, timedelta
from importlib import resources
from zoneinfo import ZoneInfo

from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_json import js_to_number
from api.common.js_regex import js_re
from api.common.zod import js_trim

# The bundled IANA data, not the host's: distro builds differ on pre-1980 Stockholm (backzone vs the Berlin link
# that ICU, and so the TS, uses).
with resources.files("tzdata.zoneinfo").joinpath("Europe/Stockholm").open("rb") as _tzfile:
  _STOCKHOLM = ZoneInfo.from_file(_tzfile, key="Europe/Stockholm")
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


def _js_trunc(x: float) -> int:
  return int(x)


def _js_floor(x: float) -> float:
  return float(math.floor(x)) if math.isfinite(x) else x


def _js_date_utc(year: float, month: float, day: float, hours: float = 0.0, minutes: float = 0.0, seconds: float = 0.0, *, full_year: bool = False) -> float:
  """`Date.UTC(year, month, day, hours, minutes, seconds)`: NaN for a non-finite part or a time value past ±8.64e15 ms.

  A year 0..99 is 19xx (not with `full_year`, as Date.parse reads one); each part is truncated toward zero and rolls
  over into the next (MakeDay, MakeTime, TimeClip). V8's MakeDay also answers NaN for a year past ±1e6 or a month past
  ±1e7 before it rolls the month over.
  """
  parts = (year, month, day, hours, minutes, seconds)
  if not all(math.isfinite(x) for x in parts):
    return math.nan
  y = _js_trunc(year)
  if 0 <= y <= 99 and not full_year:
    y += 1900
  m, dt = _js_trunc(month), _js_trunc(day)
  if abs(y) > 1_000_000 or abs(m) > 10_000_000:
    return math.nan
  ym = y + m // 12
  days = _days_from_civil(ym, m % 12 + 1, 1) + dt - 1
  ms = days * 86_400_000 + _js_trunc(hours) * 3_600_000 + _js_trunc(minutes) * 60_000 + _js_trunc(seconds) * 1000
  return float(ms) if abs(ms) <= _MAX_EPOCH_DAYS * 86_400_000 else math.nan


def _iso_string(ms: float) -> str:
  """`new Date(ms).toISOString()`; ValueError (RangeError) for an Invalid Date."""
  if math.isnan(ms) or abs(ms) > _MAX_EPOCH_DAYS * 86_400_000:
    raise ValueError("Invalid time value")
  whole = int(ms)
  days, rest = divmod(whole, 86_400_000)
  year, month, day = _civil_from_days(days)
  year_text = f"{year:04d}" if 0 <= year <= 9999 else f"{'-' if year < 0 else '+'}{abs(year):06d}"
  hours, rest = divmod(rest, 3_600_000)
  minutes, rest = divmod(rest, 60_000)
  seconds, millis = divmod(rest, 1000)
  return f"{year_text}-{month:02d}-{day:02d}T{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}Z"


def invoice_due_date(invoice_date: str, terms: int) -> str:
  """A due date left out of an invoice: the invoice date plus the terms in calendar days, for customer and supplier
  invoices alike."""
  return add_days_iso(invoice_date, terms)


def add_months_iso(iso: str, months: float) -> str:
  """Add `months` to a `YYYY-MM-DD` string and return `YYYY-MM-DD`.

  The day of month clamps to the last day of the target month (2026-03-31 minus one month is 2026-02-28), so a
  lookback window never overflows into the month after. Each part is read with `Number()` as the TS did; a result that
  is no date raises ValueError where `toISOString()` throws.
  """
  parts = [js_to_number(p) for p in iso.split("-")]
  y, m, d = (parts[i] if i < len(parts) else math.nan for i in range(3))
  total = y * 12 + (m - 1) + months
  year = _js_floor(total / 12)
  month_index = total - year * 12
  last = _js_date_utc(year, month_index + 1, 0)
  last_day = math.nan if math.isnan(last) else float(_civil_from_days(int(last) // 86_400_000)[2])
  day = math.nan if math.isnan(d) or math.isnan(last_day) else min(d, last_day)
  return _iso_string(_js_date_utc(year, month_index, day))[:10]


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
  """Today's UTC calendar date as `YYYY-MM-DD`.

  Gone from iso.ts at the f55bc8614 pin ("today" is the Swedish day); kept only for the callers whose owners' deltas
  have not moved them to `today_iso_stockholm()` yet (FOLLOWUPS platform.delta.04).
  """
  return datetime.now(UTC).date().isoformat()


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _epoch_ms(d: datetime) -> int:
  if d.tzinfo is None:
    d = d.replace(tzinfo=UTC)
  delta = d - _EPOCH
  return (delta.days * 86_400 + delta.seconds) * 1000 + delta.microseconds // 1000


_GREGORIAN_CYCLE_MS = 146_097 * 86_400_000
_YEAR_9000_MS = _days_from_civil(9000, 1, 1) * 86_400_000


def _stockholm_offset_seconds(ms: float) -> int:
  """Europe/Stockholm's UTC offset at the instant, in seconds: LMT +00:53:28 before 1879 (and before year 1), and
  past year 9000 the summer-time rule of the same day 400 years back, as ICU extends it (the weekdays repeat)."""
  if ms >= _YEAR_9000_MS:
    ms -= ((int(ms) - _YEAR_9000_MS) // _GREGORIAN_CYCLE_MS + 1) * _GREGORIAN_CYCLE_MS
  try:
    at = _EPOCH + timedelta(milliseconds=ms)
  except OverflowError:
    at = datetime(1, 1, 3, tzinfo=UTC)
  local = at.astimezone(_STOCKHOLM)
  offset = local.utcoffset()
  assert offset is not None
  return int(offset.total_seconds())


def _stockholm_wall(ms: float) -> tuple[int, int, int, int, int, int]:
  """The Stockholm wall clock at the instant as Intl prints it: year, month, day, hour (h23), minute, second. A year
  before 1 is printed without its era, so 1 BC (year 0) reads as 1."""
  local = int(ms) + _stockholm_offset_seconds(ms) * 1000
  days, rest = divmod(local, 86_400_000)
  year, month, day = _civil_from_days(days)
  hours, rest = divmod(rest, 3_600_000)
  minutes, rest = divmod(rest, 60_000)
  return (year if year >= 1 else 1 - year), month, day, hours, minutes, rest // 1000


def _stockholm_day(ms: float) -> str:
  """`Intl.DateTimeFormat('sv-SE', {timeZone: 'Europe/Stockholm', year: 'numeric', month/day: '2-digit'})`."""
  year, month, day, *_ = _stockholm_wall(ms)
  return f"{year}-{month:02d}-{day:02d}"


def today_iso_stockholm(now: datetime | None = None) -> str:
  """Today's calendar date in Europe/Stockholm as `YYYY-MM-DD`.

  Business dates (order date, delivery date, invoice date) belong to the Swedish calendar day, not UTC: near
  midnight the UTC date is still yesterday, and a delivery date is also the Riksbanken rate anchor for
  foreign-currency invoices. Given a stored instant, the Swedish calendar day it fell on. A naive datetime is UTC.
  """
  return _stockholm_day(_epoch_ms(now if now is not None else datetime.now(UTC)))


def _is_calendar_day(iso: str) -> bool:
  """A real `YYYY-MM-DD` calendar date (2026-02-31 is not one)."""
  if not is_iso_date_shaped(iso):
    return False
  days = _parse_utc_midnight(iso)
  return days is not None and _iso_from_days(days) == iso


# `[T ]hh:mm[:ss[.fff]]` followed by an offset: `Z`, `+hh`, `+hh:mm` or `+hhmm`.
_TIME_WITH_OFFSET = js_re(r"^[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,]\d+)?)?\s*(Z|[+-]\d{2}(?::?\d{2})?)$", "i")
# What Date.parse reads of the date-time bank_booking_day builds (ECMAScript format; 24:00:00 is the next day).
_DATE_TIME = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:Z|([+-])(\d{2}):(\d{2}))", re.ASCII)


def _parse_date_time(text: str) -> float:
  """`Date.parse` of the date-time `bank_booking_day` builds; NaN for a field out of range."""
  match = _DATE_TIME.fullmatch(text)
  if not match:
    return math.nan
  year, month, day, hours, minutes, seconds = (int(g) for g in match.groups()[:6])
  sign, off_h, off_m = match.group(7), match.group(8), match.group(9)
  if minutes > 59 or seconds > 59 or hours > 24 or (hours == 24 and (minutes or seconds)):
    return math.nan
  offset = 0
  if sign:
    if int(off_h) > 23 or int(off_m) > 59:
      return math.nan
    offset = (int(off_h) * 60 + int(off_m)) * (1 if sign == "+" else -1)
  ms = _js_date_utc(year, month - 1, day, hours, minutes, seconds, full_year=True)
  return math.nan if math.isnan(ms) else ms - offset * 60_000


def bank_booking_day(value: str | None) -> str | None:
  """The Swedish calendar day a bank stated for a booking, as YYYY-MM-DD, or None when the value does not start with
  a real date.

  A date is the day as written, with or without a zone (`2026-01-05`, `2026-01-05+01:00`). A date-time without an
  offset is the bank's own local time, so its date is the day. A date-time with an offset is an instant, and the day
  is the one it fell on in Stockholm: `2026-08-31T22:01:00Z` is 00:01 on 2026-09-01. Never the UTC date of an instant,
  and never the process zone's. Every reader of a bank's booking or value date goes through this rule.
  """
  text = js_trim(value or "")
  day = text[:10]
  if not _is_calendar_day(day):
    return None
  time = _TIME_WITH_OFFSET.match(text[10:])
  if not time:
    return day
  hours, minutes, seconds, zone = time.groups()
  offset = "Z" if zone.upper() == "Z" else f"{zone[:3]}:{zone[-2:] if len(zone) > 3 else '00'}"
  at = _parse_date_time(f"{day}T{hours}:{minutes}:{seconds or '00'}{offset}")
  return day if math.isnan(at) else _stockholm_day(at)


def stockholm_year_month(now: datetime | None = None) -> dict[str, int]:
  """This year and month (1-12) on the Swedish calendar, as `{"year", "month"}`."""
  today = today_iso_stockholm(now)
  return {"year": int(today[0:4]), "month": int(today[5:7])}


def previous_month_end_iso(iso: str) -> str:
  """The last day of the month before `iso`'s (`YYYY-MM-DD`)."""
  return add_days_iso(f"{iso[:7]}-01", -1)


def _stockholm_offset_minutes(ms: float) -> float:
  """Minutes Europe/Stockholm is ahead of UTC at the instant (60 in winter, 120 in summer), read back from the wall
  clock Intl prints through Date.UTC as the TS did (so a wall year 0..99 reads as 19xx there too). An Invalid Date
  raises ValueError where formatToParts threw a RangeError."""
  if math.isnan(ms):
    raise ValueError("Invalid time value")
  year, month, day, hours, minutes, seconds = _stockholm_wall(ms)
  wall = _js_date_utc(year, month - 1, day, hours, minutes, seconds)
  return float(math.floor((wall - ms) / 60_000 + 0.5))


def stockholm_wall_time_to_utc(iso_date: str, time: str) -> datetime:
  """A Swedish wall-clock time (`YYYY-MM-DD`, `HH:MM`) as the instant it is: 09:00 is 07:00Z in summer and 08:00Z
  in winter. The offset is read again at the first estimate so a time just after a clock change lands right.

  Parts are read with `Number()`; an Invalid Date raises ValueError (Intl's RangeError).
  """
  pieces = time.split(":")
  hours = js_to_number(pieces[0])
  minutes = js_to_number(pieces[1]) if len(pieces) > 1 else math.nan
  as_utc = _js_date_utc(js_to_number(iso_date[0:4]), js_to_number(iso_date[5:7]) - 1, js_to_number(iso_date[8:10]), hours, minutes)
  estimate = as_utc - _stockholm_offset_minutes(as_utc) * 60_000
  instant = as_utc - _stockholm_offset_minutes(estimate) * 60_000
  return _EPOCH + timedelta(milliseconds=instant)


def end_of_day_iso_stockholm(iso_date: str) -> str:
  """The last second of a Swedish calendar day (`YYYY-MM-DD`) as an ISO instant: 21:59:59Z in summer, 22:59:59Z in
  winter. For things a Swedish bank grants "through" a date, such as a consent's validUntil: its day ends at midnight
  in Stockholm, not in UTC. An unparseable date raises ValueError where the TS threw.
  """
  days = _parse_utc_midnight(iso_date)
  at_utc_midnight_end = math.nan if days is None else float(days * 86_400_000 + 86_399_000)
  if abs(at_utc_midnight_end) > _MAX_EPOCH_DAYS * 86_400_000:
    at_utc_midnight_end = math.nan
  # Sweden changes clocks at 01:00 UTC, never within the last hours of a day, so the offset at 23:59:59Z is the
  # offset at the local end of that day.
  instant = at_utc_midnight_end - _stockholm_offset_minutes(at_utc_midnight_end) * 60_000
  text = _iso_string(instant)
  return text[:-5] + "Z" if text.endswith(".000Z") else text


def has_ended(period_end: str, today: str) -> bool:
  """Whether a year or period has ended: its last day has passed in Sweden, both dates YYYY-MM-DD and `today` as
  `today_iso_stockholm` gives it. The last day itself is still running: a year cannot be closed, a declaration filed
  or a balance read as final on it."""
  return period_end < today


def is_past_due(due_date: str, today: str) -> bool:
  """Whether a due date has passed: it lies before `today` (both YYYY-MM-DD, today as `today_iso_stockholm` gives
  it). The due date itself is still on time. The one date rule behind every "Förfallen": customer invoices, a
  registered supplier invoice's nightly flip, the status a reversal writes, the reskontra's ageing and the Inkorg's
  unregistered invoices all read it."""
  return due_date < today


def days_past_due(due_date: str, today: str) -> int | float:
  """Whole days past the due date; 0 until it has passed."""
  return days_between_iso(due_date, today) if is_past_due(due_date, today) else 0
