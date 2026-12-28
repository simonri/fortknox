"""The ISO-week and month helpers of src/lib/forecast/calendar.ts (reports.api.11), copied verbatim ahead of reports by
tenancy.api.05 for the byrå tasks (api.teams.tasks): pure functions, so a raising stub would break every week view.
A stub row of reports (stubs/tenancy.csv), pinned by tests/tenancy/test_byra_task_schedule.py; reports replaces it
with its port of the file.
"""

import calendar
from datetime import date

from api.common.dates import add_days_iso


def iso_weekday(iso: str) -> int:
  """1 = Monday ... 7 = Sunday."""
  year, month, day = (int(part) for part in iso[:10].split("-"))
  return calendar.weekday(year, month, day) + 1


def start_of_iso_week(iso: str) -> str:
  """The Monday of the ISO week `iso` falls in."""
  return add_days_iso(iso, 1 - iso_weekday(iso))


def iso_week_label(iso: str) -> str:
  """The ISO week label, e.g. 2026-W44: the week belongs to the year its Thursday falls in."""
  thursday = add_days_iso(iso, 4 - iso_weekday(iso))
  year, month, day = (int(part) for part in thursday.split("-"))
  ordinal = (date(year, month, day) - date(year, 1, 1)).days
  return f"{year}-W{ordinal // 7 + 1:02d}"


def forecast_end(today: str, weeks: int) -> str:
  """The last day of a forecast of `weeks` ISO weeks, the current week counted first."""
  return add_days_iso(start_of_iso_week(today), 7 * weeks - 1)


def month_of(iso: str) -> str:
  """`YYYY-MM` of a date."""
  return iso[:7]


def day_in_month(month: str, day: int) -> str:
  """The day `day` (clamped to the month's length) of month `YYYY-MM`."""
  year, m = (int(part) for part in month.split("-"))
  last = calendar.monthrange(year, m)[1]
  return f"{month}-{min(day, last):02d}"


def add_months(month: str, delta: int) -> str:
  """`YYYY-MM` shifted by `delta` months."""
  year, m = (int(part) for part in month.split("-"))
  index = year * 12 + (m - 1) + delta
  shifted_year = index // 12
  return f"{shifted_year}-{index - shifted_year * 12 + 1:02d}"


def months_between(from_: str, to: str) -> list[str]:
  """Every `YYYY-MM` from `from_` through `to`, inclusive."""
  months = []
  month = from_
  while month <= to:
    months.append(month)
    month = add_months(month, 1)
  return months
