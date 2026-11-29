"""Work-schedule divisors and the degree-adjusted monthly salary (port of src/lib/salary/work-schedule.ts, ported early
by salary.api.01). Computed on the TS's doubles; roundOre is round_ore_double. Pinned by tests/parity/salary
(work_schedule_*)."""

import math
from typing import Any

from api.money import round_ore_double, to_double

# Legacy CBA convention: 52 weeks x 40 hours / 12 months, truncated.
LEGACY_HOURLY_DIVISOR = 173
# Legacy convention: 52 weeks x 5 workdays / 12 months, rounded down.
LEGACY_DAILY_DIVISOR = 21

DEFAULT_HOURS_PER_WEEK = 40
DEFAULT_WORKDAYS_PER_WEEK = 5

# Upper bound of salary_absence_days.hours / salary_worked_days.hours.
MAX_HOURS_PER_DATE = 24


def _num(value: Any) -> float:
  """Number(value) for the numbers and nulls these helpers get (Number(null) is 0)."""
  if value is None:
    return 0.0
  try:
    return to_double(value)
  except (TypeError, ValueError, ArithmeticError):
    return math.nan


def hourly_divisor(hours_per_week: Any) -> float:
  """Monthly salary -> hourly rate divisor for a weekly hours schedule."""
  hours = DEFAULT_HOURS_PER_WEEK if hours_per_week is None else to_double(hours_per_week)
  if hours == DEFAULT_HOURS_PER_WEEK:
    return LEGACY_HOURLY_DIVISOR
  return round_ore_double((hours * 52) / 12)


def daily_divisor(workdays_per_week: Any) -> float:
  """Monthly salary -> daily rate divisor for a weekly workdays schedule."""
  days = DEFAULT_WORKDAYS_PER_WEEK if workdays_per_week is None else to_double(workdays_per_week)
  if days == DEFAULT_WORKDAYS_PER_WEEK:
    return LEGACY_DAILY_DIVISOR
  return round_ore_double((days * 52) / 12)


def scheduled_hours_per_day(hours_per_week: Any, workdays_per_week: Any) -> float:
  """THE length of a day for per-day registrations: hours_per_week / workdays_per_week, each falling back to its
  default (40 / 5) when missing or not positive."""
  hours = _num(hours_per_week) if _num(hours_per_week) > 0 else DEFAULT_HOURS_PER_WEEK
  days = _num(workdays_per_week) if _num(workdays_per_week) > 0 else DEFAULT_WORKDAYS_PER_WEEK
  return hours / days


def degree_adjusted_monthly_salary(monthly_salary: Any, employment_degree: Any) -> float:
  """The monthly pay the employee earns: the full-time monthly_salary x degree / 100, roundOre'd (degree 100 when
  unset). Every consumer that turns monthly_salary into money goes through this."""
  degree = 100.0 if employment_degree is None else to_double(employment_degree)
  return round_ore_double((to_double(monthly_salary) if monthly_salary else 0.0) * (degree / 100))


def default_day_hours(hours_per_week: Any, workdays_per_week: Any) -> float:
  """One scheduled day in the two decimals the hours columns store, rounded UP (13.34, not 13.33, for 40 h / 3 d);
  the epsilon keeps float noise from ceiling a clean value up a step."""
  per_day = scheduled_hours_per_day(hours_per_week, workdays_per_week)
  return min(MAX_HOURS_PER_DATE, math.ceil(per_day * 100 - 1e-6) / 100)
