"""Pure date helpers for recurring invoice schedules (port of src/lib/invoices/recurring-run-date.ts, ported early by
invoicing.api.02, at head by invoicing.delta.04).

The dialog, the routes and the cron agree on what "the schedule's grid" means: every run date has day =
min(day_of_month, last day of that month), and the month phase is fixed by the first run date.
"""

import calendar
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from api.common.invariants.iso_date import is_iso_date_shaped

_STOCKHOLM = ZoneInfo("Europe/Stockholm")


def last_day_of_month(year: int, month_index0: int) -> int:
  """Last day of the month (1-indexed result, 0-indexed month); month indexes past 11 roll into later years."""
  year += month_index0 // 12
  return calendar.monthrange(year, month_index0 % 12 + 1)[1]


def iso_from_parts(year: int, month_index0: int, day: int) -> str:
  return f"{str(year).zfill(4)}-{str(month_index0 + 1).zfill(2)}-{str(day).zfill(2)}"


def parse_iso_date(iso: str) -> tuple[int, int, int] | None:
  """Calendar-validated (year, month0, day) of a yyyy-mm-dd string, or None."""
  if not is_iso_date_shaped(iso):
    return None
  year = int(iso[0:4])
  month0 = int(iso[5:7]) - 1
  day = int(iso[8:10])
  if month0 < 0 or month0 > 11 or day < 1 or day > last_day_of_month(year, month0):
    return None
  return year, month0, day


def run_date_matches_day_of_month(iso: str, day_of_month: int) -> bool:
  """True when `iso` is a calendar-valid date whose day is exactly where day_of_month lands in that month (31 ->
  28/29/30 in shorter months). A run date off the grid would make the cron drift, so both write paths refuse it."""
  parsed = parse_iso_date(iso)
  if parsed is None:
    return False
  year, month0, day = parsed
  return day == min(day_of_month, last_day_of_month(year, month0))


def first_run_date_on_or_after(from_iso: str, day_of_month: int) -> str:
  """The first date on or after `from_iso` on the schedule grid for day_of_month: this month's occurrence if it has not
  passed, otherwise next month's (31 -> 28/29/30 in shorter months). The one definition of "the first run date for a day
  of the month": compute_initial_run_date and the create dialog both derive from it."""
  start = parse_iso_date(from_iso)
  if start is None:
    raise ValueError(f"invalid date: {from_iso}")
  if not isinstance(day_of_month, int) or day_of_month < 1 or day_of_month > 31:
    raise ValueError(f"invalid day_of_month: {day_of_month}")
  year, month0, day = start
  this_month_day = min(day_of_month, last_day_of_month(year, month0))
  if day <= this_month_day:
    return iso_from_parts(year, month0, this_month_day)
  next_year = year + 1 if month0 == 11 else year
  next_month0 = (month0 + 1) % 12
  return iso_from_parts(next_year, next_month0, min(day_of_month, last_day_of_month(next_year, next_month0)))


def align_run_date_to_day(iso: str, day_of_month: int) -> str:
  parsed = parse_iso_date(iso)
  if parsed is None:
    return iso
  year, month0, _ = parsed
  return iso_from_parts(year, month0, min(day_of_month, last_day_of_month(year, month0)))


def project_run_dates(first_iso: str, day_of_month: int, interval_months: int, count: int) -> list[str]:
  parsed = parse_iso_date(first_iso)
  if parsed is None or count <= 0:
    return []
  out = [first_iso]
  year, month0, _ = parsed
  while len(out) < count:
    m = month0 + interval_months
    year += m // 12
    month0 = m % 12
    out.append(iso_from_parts(year, month0, min(day_of_month, last_day_of_month(year, month0))))
  return out


def get_stockholm_date_hour(instant: datetime) -> tuple[str, int]:
  """The calendar date (yyyy-mm-dd) and hour (0-23) in Europe/Stockholm for an instant (DST-aware)."""
  local = (instant if instant.tzinfo else instant.replace(tzinfo=UTC)).astimezone(_STOCKHOLM)
  return f"{local.year:04d}-{local.month:02d}-{local.day:02d}", local.hour
