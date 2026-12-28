"""Months of a budget year as 'YYYY-MM' strings (port of src/lib/budgets/months.ts).

A budget month is a whole calendar month. A räkenskapsår that starts mid month (a first year from the registration day) owns
its start month in full, which the database checks too (enforce_budget_line_month)."""

import re
from calendar import monthrange

_MONTH = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")


def is_budget_month(value: str) -> bool:
  return _MONTH.fullmatch(value) is not None


def month_of(iso_date: str) -> str:
  return iso_date[:7]


def first_day_of(month: str) -> str:
  return f"{month}-01"


def last_day_of(month: str) -> str:
  return f"{month}-{monthrange(int(month[:4]), int(month[5:7]))[1]:02d}"


def months_between(from_month: str, to_month: str) -> list[str]:
  """Every month from `from_month` through `to_month`, both included."""
  first, last = (int(month[:4]) * 12 + int(month[5:7]) - 1 for month in (from_month, to_month))
  return [f"{n // 12:04d}-{n % 12 + 1:02d}" for n in range(first, last + 1)]


def fiscal_year_months(period_start: str, period_end: str) -> list[str]:
  return months_between(month_of(period_start), month_of(period_end))


def calendar_month_of(month: str) -> str:
  """'2026-03' -> '03', the calendar month two years share."""
  return month[5:7]
