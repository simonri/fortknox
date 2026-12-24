"""Days off for staff who work fewer than five days a week (port of src/lib/salary/vacation-net-days.ts, ported early by
salary.delta.06).

Semesterlagen gives every employee 25 paid semesterdagar (4 §) and leave as long as a full-timer's to someone with a
lower sysselsättningsgrad (12 a §), taken in whole days (3 a §). So a 4-day week keeps its 25 paid days and takes them
as 20 days off: 25 x 4 / 5, rounded up when the schedule does not divide evenly (3.5 days a week: 18 days off).

Pay, saving (18 §) and the year-end payout (26 a §) all count paid days, so the vacation ledger stays in paid days and
only the days on a vacation line are converted: each day off uses `paid_days_per_day_off` paid days, frozen on the
payslip that booked it (salary_run_employees.vacation_paid_days_per_day_off). A schedule of five days or more converts
one for one (9 §). Computed on the TS's doubles.
"""

import math
from typing import Any

from api.money import js_math_round, round_ore_double, to_double
from api.salary.work_schedule import DEFAULT_WORKDAYS_PER_WEEK

_PAID_DAYS_SCALE = 10_000


def round_paid_days(n: float) -> float:
  """Paid days carry four decimals: a day off at 3.5 days a week is 25/18 paid days, and two decimals would leave 18
  such days 0.02 over the 25."""
  if n == 0 or not math.isfinite(n):
    return n
  return js_math_round(n * _PAID_DAYS_SCALE) / _PAID_DAYS_SCALE


def _short_week(workdays_per_week: Any) -> float | None:
  days = to_double(workdays_per_week) if workdays_per_week is not None else 0.0
  return days if 0 < days < DEFAULT_WORKDAYS_PER_WEEK else None


def days_off_per_year(paid_days: float, workdays_per_week: Any) -> float:
  """The days off a year's paid days give at this schedule (Semesterlagen 12 a §)."""
  days = _short_week(workdays_per_week)
  if days is None or not paid_days > 0:
    return paid_days
  # The epsilon keeps float noise (25 x 4.2 / 5 = 21.000000000000004) from rounding a whole day up to the next.
  return math.ceil((paid_days * days) / DEFAULT_WORKDAYS_PER_WEEK - 1e-9)


def paid_days_per_day_off(paid_days: float, workdays_per_week: Any) -> float:
  """Paid days one day off uses: 25 / 20 = 1.25 at four days a week, else 1."""
  days_off = days_off_per_year(paid_days, workdays_per_week)
  if not days_off > 0 or days_off == paid_days:
    return 1
  return paid_days / days_off


def stored_paid_days_per_day_off(factor: Any) -> float:
  """The factor a stored payslip row carries: NULL (rows calculated before the column existed) and anything not
  positive count one for one, which is what those rows were booked with."""
  n = to_double(factor) if factor is not None else 0.0
  return n if n > 0 else 1


def paid_days_as_days_off(paid_days: float, factor: Any) -> float:
  """Days off a number of paid days comes to, for display next to the paid figure."""
  return round_ore_double(paid_days / stored_paid_days_per_day_off(factor))
