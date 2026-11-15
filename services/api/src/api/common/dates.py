"""Pure UTC arithmetic on `YYYY-MM-DD` strings; port of src/lib/dates/iso.ts.

Every helper here is deliberately UTC: accounting dates are calendar dates with no wall-clock component, and doing
the arithmetic at `T00:00:00Z` means no DST edge can shift a day. None of these is a substitute for a
Europe/Stockholm "today", which differs from `today_iso_utc()` around midnight Swedish time; use
`today_iso_stockholm()` for business dates.
"""

import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

_STOCKHOLM = ZoneInfo("Europe/Stockholm")
_ISO_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def _parse_utc_midnight(iso: str) -> date:
  """`new Date(iso + 'T00:00:00Z')` as a calendar date.

  V8 accepts any day 01..31 in any month and rolls an overflow into the next month ('2026-02-30' is 2026-03-02); a
  month outside 01..12 or a malformed string is an Invalid Date, which `toISOString()` throws on (ValueError here).
  """
  match = _ISO_DATE.fullmatch(iso)
  if not match:
    raise ValueError(f"Invalid time value: {iso!r}")
  year, month, day = (int(g) for g in match.groups())
  if not 1 <= month <= 12 or not 1 <= day <= 31:
    raise ValueError(f"Invalid time value: {iso!r}")
  return date(year, month, 1) + timedelta(days=day - 1)


def add_days_iso(iso: str, days: int) -> str:
  """Add `days` to a `YYYY-MM-DD` string in pure UTC and return `YYYY-MM-DD`."""
  return (_parse_utc_midnight(iso) + timedelta(days=days)).isoformat()


def days_between_iso(from_: str, to: str) -> int:
  """Whole days from `from_` to `to` (both `YYYY-MM-DD`); negative when `to` is earlier."""
  return (_parse_utc_midnight(to) - _parse_utc_midnight(from_)).days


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
