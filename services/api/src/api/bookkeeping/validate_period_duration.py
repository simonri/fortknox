"""Fiscal period duration per BFL 3 kap. (port of lib/bookkeeping/validate-period-duration.ts, ported early by
bookkeeping.api.01).

Maximum 18 months for any fiscal period (first year may be extended). Normal ongoing periods are 12 months. There is
NO minimum length: BFL 3 kap 3 § expressly allows a räkenskapsår shorter than 12 months when bokföringsskyldigheten
begins or the year is re-laid, with no floor (Bolagsverket: the first year may be "hur kort som helst"). A form bound
to the calendar year (fiscalYearLockedToCalendar, an enskild firma) ends on 31 December, and only its first year may
start after 1 January.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, NamedTuple

from api.bookkeeping.js_dates import last_day_of_month

type PeriodDurationRule = Literal[
  "end_not_after_start",
  "not_calendar_year_end",
  "not_calendar_year_start",
  "start_not_first_of_month",
  "end_not_month_end",
  "exceeds_18_months",
]


class DateParts(NamedTuple):
  year: int
  month: int
  day: int


def parse_date_parts(date_str: str) -> DateParts:
  """A YYYY-MM-DD string as its numeric parts, without timezone issues."""
  year, month, day = (int(p) for p in date_str.split("-"))
  return DateParts(year, month, day)


def months_between(start: str, end: str) -> int:
  """Calendar months between two dates, inclusive of partial months: a mid-month start counts the start month fully,
  which is conservative for the 18-month cap check."""
  s = parse_date_parts(start)
  e = parse_date_parts(end)
  return (e.year - s.year) * 12 + (e.month - s.month) + 1


def exceeds_fiscal_year_cap(start: str, end: str) -> bool:
  """exceedsFiscalYearCap: whether a räkenskapsår runs past the 18 months of BFL 3 kap., counted as months_between
  counts: a mid-month start takes its month in full, which also puts a year starting on the last of a month over the
  line by that one day."""
  return months_between(start, end) > 18


def is_first_fiscal_period(start: str, other_starts: Iterable[str]) -> bool:
  """isFirstFiscalPeriod: a company's first räkenskapsår is the one no recorded year starts before. The year behind a
  gap has an earlier year, so it is not the first; a lone year starting on the 1st stays first, because the app cannot
  know of years kept elsewhere. `other_starts` may hold `start` itself."""
  return not any(other < start for other in other_starts)


@dataclass(frozen=True, slots=True)
class PeriodDurationIssue:
  """Which BFL 3 kap. shape rule a period's dates break."""

  rule: PeriodDurationRule
  # The English sentence validatePeriodDuration has always returned.
  message: str
  # Calendar months counted, set for exceeds_18_months.
  months: int | None = None


def check_period_duration(start: str, end: str, *, is_first_period: bool = False, calendar_year_only: bool = False) -> PeriodDurationIssue | None:
  """A fiscal period's duration and date constraints, naming the rule that failed; None when valid."""
  start_parts = parse_date_parts(start)
  end_parts = parse_date_parts(end)

  # End must be after start (YYYY-MM-DD strings order lexicographically).
  if end <= start:
    return PeriodDurationIssue("end_not_after_start", "Period end must be after period start")

  # The form is bound to the calendar year (fiscal_year_locked_to_calendar); ported ahead of bookkeeping.delta.22 by
  # tenancy.delta.07, which creates companies through it.
  if calendar_year_only:
    if end_parts.month != 12 or end_parts.day != 31:
      return PeriodDurationIssue("not_calendar_year_end", "Period end must be 31 December for a calendar-year form (BFL 3 kap.)")
    if not is_first_period and (start_parts.month != 1 or start_parts.day != 1):
      return PeriodDurationIssue("not_calendar_year_start", "Period start must be 1 January for a calendar-year form (BFL 3 kap.)")

  # Start on the 1st of a month, unless this is the first fiscal period (BFL 3 kap. 1 § for subsequent years,
  # 3 kap. 3 § for the first).
  if start_parts.day != 1 and not is_first_period:
    return PeriodDurationIssue(
      "start_not_first_of_month",
      "Period start must be the 1st of a month: only the company's first fiscal year may start mid-month (BFL 3 kap. 1 and 3 §§)",
    )

  # End on the last day of a month (new Date(year, month, 0).getDate(), which rolls an out-of-range month over).
  if end_parts.day != last_day_of_month(end_parts.year, end_parts.month):
    return PeriodDurationIssue("end_not_month_end", "Period end must be the last day of a month")

  # Max 18 months per BFL 3 kap. No minimum.
  if exceeds_fiscal_year_cap(start, end):
    months = months_between(start, end)
    return PeriodDurationIssue("exceeds_18_months", f"Period duration {months} months exceeds maximum 18 months (BFL 3 kap.)", months)

  return None


def validate_period_duration(start: str, end: str, *, is_first_period: bool = False, calendar_year_only: bool = False) -> str | None:
  """None when valid, else the English message of the broken rule."""
  issue = check_period_duration(start, end, is_first_period=is_first_period, calendar_year_only=calendar_year_only)
  return issue.message if issue is not None else None
