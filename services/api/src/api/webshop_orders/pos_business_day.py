"""When a point-of-sale business day can be read (port of src/lib/pos-sales/business-day.ts).

A restaurant's business day runs past midnight, so day D is read the next morning, from READY_HOUR Swedish time on D + 1, when the
venue has closed and the provider has finished its report. Before that hour the latest closed day is D - 2.
"""

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from api.common.dates import add_days_iso, today_iso_stockholm

READY_HOUR = 6
_READY_MINUTE = 15
"""Minutes past READY_HOUR the morning run aims for, off the round hour every cron uses."""

_STOCKHOLM = ZoneInfo("Europe/Stockholm")


def latest_closed_business_day(now: datetime | None = None) -> str:
  """The latest business day that is closed at `now`."""
  now = now or datetime.now(UTC)
  return add_days_iso(today_iso_stockholm(now), -1 if now.astimezone(_STOCKHOLM).hour >= READY_HOUR else -2)


def _morning_run(day: str) -> datetime:
  return datetime.combine(date.fromisoformat(day), time(READY_HOUR, _READY_MINUTE), _STOCKHOLM).astimezone(UTC)


def next_morning_run(now: datetime | None = None) -> datetime:
  """The next morning run after `now`: 06:15 Swedish time, today or tomorrow."""
  now = now or datetime.now(UTC)
  today = today_iso_stockholm(now)
  today_run = _morning_run(today)
  return today_run if today_run > now else _morning_run(add_days_iso(today, 1))


def dates_between(from_: str, to: str, limit: int = 366) -> list[str]:
  """Every date from `from_` to `to`, both included, ascending; empty when `from_` is after `to`."""
  out: list[str] = []
  day = from_
  while day <= to and len(out) < limit:
    out.append(day)
    day = add_days_iso(day, 1)
  return out
