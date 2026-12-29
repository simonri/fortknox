"""The first räkenskapsår of a newly registered aktiebolag (port of src/lib/formation/fiscal-year.ts): it starts the day
Bolagsverket registers the company and ends at the first year-end the bolagsordning gives, or, when the founders chose
to, at the one after it while the year stays within the 18-month cap (exceeds_fiscal_year_cap, the one definition)."""

import calendar
from typing import TypedDict

from api.bookkeeping.validate_period_duration import exceeds_fiscal_year_cap


class FirstFiscalYear(TypedDict):
  start: str
  end: str
  extended: bool


def _last_day_of_month(year: int, month: int) -> str:
  return f"{year}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}"


def year_end_month(start_month: int) -> int:
  """The month a fiscal year starting in `start_month` ends in."""
  return 12 if start_month == 1 else start_month - 1


def first_fiscal_year(registration_date: str, start_month: int, extend: bool) -> FirstFiscalYear:
  year, month = (int(part) for part in registration_date.split("-")[:2])
  end_month = year_end_month(start_month)
  end_year = year if month <= end_month else year + 1
  if extend:
    longer = _last_day_of_month(end_year + 1, end_month)
    if not exceeds_fiscal_year_cap(registration_date, longer):
      return {"start": registration_date, "end": longer, "extended": True}
  return {"start": registration_date, "end": _last_day_of_month(end_year, end_month), "extended": False}
