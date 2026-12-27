"""Calendar arithmetic for depreciation plans, on ISO dates (yyyy-MM-dd) as whole day numbers
(src/lib/bokslut/assets/plan-calendar.ts). Pure.

Month steps clamp to the last day of the target month (31 Jan + 1 month is 28 or 29 Feb), the convention the asset
engine has always used.
"""

from calendar import monthrange
from datetime import date, timedelta


def _parse(iso: str) -> date:
  return date.fromisoformat(iso[:10])


def add_months(day: date, months: int) -> date:
  """`months` calendar months after `day`, clamped to the month's end."""
  years, month = divmod(day.month - 1 + months, 12)
  year = day.year + years
  return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def months_between_dates(start: date, end_exclusive: date) -> float:
  """Months from `start` (inclusive) to `end_exclusive`, fractional: whole clamped calendar months, then the
  remaining days as a share of the month that follows. 0 when the end is not after the start."""
  if end_exclusive <= start:
    return 0.0
  whole = (end_exclusive.year - start.year) * 12 + end_exclusive.month - start.month
  if add_months(start, whole) > end_exclusive:
    whole -= 1
  step_start = add_months(start, whole)
  step_end = add_months(start, whole + 1)
  return whole + (end_exclusive - step_start).days / (step_end - step_start).days


def add_days_iso(iso: str, days: int) -> str:
  return (_parse(iso) + timedelta(days)).isoformat()


def add_months_iso(iso: str, months: int) -> str:
  """`months` calendar months after `iso`, the day clamped to the month's end."""
  return add_months(_parse(iso), months).isoformat()


def days_inclusive(from_iso: str, to_iso: str) -> int:
  """Inclusive day count of [from, to]; 0 when `to` is before `from`."""
  return max(0, (_parse(to_iso) - _parse(from_iso)).days + 1)


def months_between(start_iso: str, end_exclusive_iso: str) -> float:
  """`months_between_dates` on ISO dates."""
  return months_between_dates(_parse(start_iso), _parse(end_exclusive_iso))
