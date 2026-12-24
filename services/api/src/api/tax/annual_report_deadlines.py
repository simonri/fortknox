"""The two statutory limits after a räkenskapsår ends (port of src/lib/tax/annual-report-deadlines.ts, ported early by
tax.api.01): the årsstämma (or ordinarie föreningsstämma) within six months (ABL 7 kap. 10 §, EFL 6 kap. 9 §) and the
årsredovisning at Bolagsverket within seven months (ÅRL 8 kap. 3 §). The deadline calendar (deadline_config) generates
its rows from the same counts.
"""

import calendar
from typing import NamedTuple

ANNUAL_MEETING_MONTHS = 6
BOLAGSVERKET_FILING_MONTHS = 7


class YearEndLimit(NamedTuple):
  year: int
  month0: int
  """0-11."""
  day: int


def last_day_months_after_year_end(end_year: int, end_month: int, months: int) -> YearEndLimit:
  """The last day of the month `months` after a räkenskapsår that ends in `end_month` (1-12) of `end_year`. Swedish
  räkenskapsår end on the last day of a calendar month (BFL 3 kap.), so this is the statutory limit."""
  years, month0 = divmod(end_month - 1 + months, 12)
  year = end_year + years
  return YearEndLimit(year=year, month0=month0, day=calendar.monthrange(year, month0 + 1)[1])


def deadline_after_year_end(period_end: str, months: int) -> str:
  """The same limit as an ISO date, for a räkenskapsår ending on `period_end` (YYYY-MM-DD)."""
  limit = last_day_months_after_year_end(int(period_end[:4]), int(period_end[5:7]), months)
  return f"{limit.year}-{limit.month0 + 1:02d}-{limit.day:02d}"
