"""Default period selection for the VAT declaration view (src/lib/vat/period-defaults.ts).

A momsdeklaration can only ever be filed for a period that has ENDED, so the view defaults to the most recently ended
month/quarter instead of the current one.

Monthly filers below the 40 MSEK threshold declare month M on the 12th of M+2 (17th when that deadline lands in January or
August), mirroring api.tax.deadline_config. Until that deadline has passed, the declaration the user actually has open is
M-2, not M-1, so the default tracks the deadline. Over-40M companies declare M on the 26th of M+1, which makes the most
recently ended month the due one year-round.

Helårsmoms periods are räkenskapsår, keyed by the calendar year they end in (api.vat.filing_record); `fiscal_year_end_month`
places them and defaults to December. Their declaration falls due within the twelve months after the year ends, so the most
recently ended räkenskapsår is the open one.
"""

from datetime import date, datetime
from typing import Literal, TypedDict

from api.tax.swedish_holidays import adjust_deadline_to_next_banking_day

type VatPeriodType = Literal["monthly", "quarterly", "yearly"]


class VatPeriodDefault(TypedDict):
  year: int
  period: int  # 1-12 for monthly, 1-4 for quarterly, always 1 for yearly.


def _swedish_day(today: datetime | None) -> date:
  # Imported on call, like the deadline config below: both import the companies, which reach back into this package.
  from api.common.dates import today_iso_stockholm

  return date.fromisoformat(today_iso_stockholm(today))


def _running_fiscal_year(today: datetime | None, fiscal_year_end_month: int) -> int:
  """The räkenskapsår running on `today`, keyed by the year it ends in: a year ending in June runs from July, so from July
  on it is next year's."""
  now = _swedish_day(today)
  return now.year + 1 if now.month > fiscal_year_end_month else now.year


def _previous_month(year: int, month: int, months_back: int) -> VatPeriodDefault:
  years, zero_based = divmod(month - 1 - months_back, 12)
  return {"year": year + years, "period": zero_based + 1}


def _quarter(month: int) -> int:
  return (month + 2) // 3


def last_ended_calendar_period(period_type: Literal["monthly", "quarterly"], today: datetime | None = None) -> VatPeriodDefault:
  """lastEndedCalendarPeriod: the calendar month or quarter that ended most recently. A declaration that is filed after its
  period, such as the periodisk sammanställning (due the 25th of the month after the period), is open for this one; the
  running period cannot be filed yet."""
  now = _swedish_day(today)
  if period_type == "monthly":
    return _previous_month(now.year, now.month, 1)
  quarter = _quarter(now.month)
  return {"year": now.year - 1, "period": 4} if quarter == 1 else {"year": now.year, "period": quarter - 1}


def most_recent_ended_vat_period(
  period_type: VatPeriodType, today: datetime | None = None, *, over_40m: bool = False, fiscal_year_end_month: int | None = None
) -> VatPeriodDefault:
  """mostRecentEndedVatPeriod: the latest ended VAT period that is currently relevant for filing."""
  from api.tax.deadline_config import get_vat_deadline_for_period

  if period_type == "yearly":
    return {"year": _running_fiscal_year(today, 12 if fiscal_year_end_month is None else fiscal_year_end_month) - 1, "period": 1}
  if period_type == "monthly":
    most_recent_ended = last_ended_calendar_period("monthly", today)
    if over_40m:
      return most_recent_ended
    now = _swedish_day(today)
    due_this_month = _previous_month(now.year, now.month, 2)
    deadline = get_vat_deadline_for_period("monthly", due_this_month["year"], due_this_month["period"], {"vat_taxable_base_over_40m": False})
    if deadline is None:
      return most_recent_ended
    # DeadlineInstance.month is the TS's 0-11.
    adjusted = adjust_deadline_to_next_banking_day(date(deadline.year, deadline.month + 1, deadline.day))
    return due_this_month if now <= adjusted else most_recent_ended
  return last_ended_calendar_period("quarterly", today)


def current_vat_period(period_type: VatPeriodType, today: datetime | None = None, *, fiscal_year_end_month: int | None = None) -> VatPeriodDefault:
  """currentVatPeriod: the period that is running today, the first one that cannot be filed yet."""
  if period_type == "yearly":
    return {"year": _running_fiscal_year(today, 12 if fiscal_year_end_month is None else fiscal_year_end_month), "period": 1}
  now = _swedish_day(today)
  return {"year": now.year, "period": now.month if period_type == "monthly" else _quarter(now.month)}


def next_vat_period(period_type: VatPeriodType, period: VatPeriodDefault) -> VatPeriodDefault:
  """nextVatPeriod: the period immediately after `period`, rolling over the year boundary."""
  periods_per_year = 12 if period_type == "monthly" else 4 if period_type == "quarterly" else 1
  if period["period"] >= periods_per_year:
    return {"year": period["year"] + 1, "period": 1}
  return {"year": period["year"], "period": period["period"] + 1}


def compare_vat_periods(a: VatPeriodDefault, b: VatPeriodDefault) -> int:
  """compareVatPeriods: negative when `a` ends before `b`, zero when equal, positive otherwise."""
  return a["year"] - b["year"] if a["year"] != b["year"] else a["period"] - b["period"]
