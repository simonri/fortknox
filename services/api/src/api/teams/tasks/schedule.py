"""The schedule of a byrå recurring task (port of src/lib/byra/tasks/schedule.ts; public.byra_task_rules), and the one
home of the rule that says on which days a task falls due: weekly on an ISO weekday (1 = Monday), or monthly on a day
of the month, where a month shorter than that day uses its last day (the 31st falls on 30 November and on the 28th or
29th in February). A rule is in force from starts_on up to the day before ended_on. The tasks of a week are computed
from this when the week is shown; nothing copies them into rows (issue #4152).
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from api.common.dates import add_days_iso
from api.reports.forecast_calendar import add_months, day_in_month, iso_weekday, month_of

TASK_CADENCES = ("weekly", "monthly")
type TaskCadence = Literal["weekly", "monthly"]


class TaskSchedule(TypedDict):
  cadence: TaskCadence
  # Weekly: 1 = Monday ... 7 = Sunday. None on a monthly rule.
  weekday: int | None
  # Monthly: 1 to 31. None on a weekly rule.
  month_day: int | None


# A schedule and the days it is in force (starts_on, ended_on; both YYYY-MM-DD, ended_on the first day without it):
# a rule row, or any mapping with those keys.
type TaskRuleDays = Mapping[str, Any]


def schedule_for(cadence: TaskCadence, weekday: int | None, month_day: int | None) -> TaskSchedule:
  """The schedule of a cadence: its own day, and None for the day field the cadence does not use."""
  return {
    "cadence": cadence,
    "weekday": weekday if cadence == "weekly" else None,
    "month_day": month_day if cadence == "monthly" else None,
  }


def due_dates_between(rule: TaskRuleDays, from_: str, to: str) -> list[str]:
  """Every day from `from_` through `to` (YYYY-MM-DD, inclusive) the rule falls due on, earliest first."""
  starts_on = rule["starts_on"]
  ended_on = rule.get("ended_on")
  first = from_ if from_ > starts_on else starts_on
  last_in_force = add_days_iso(ended_on, -1) if ended_on else None
  last = last_in_force if last_in_force is not None and last_in_force < to else to
  if first > last:
    return []

  days: list[str] = []
  if rule["cadence"] == "weekly":
    weekday = rule.get("weekday")
    if not weekday:
      return days
    day = add_days_iso(first, (weekday - iso_weekday(first) + 7) % 7)
    while day <= last:
      days.append(day)
      day = add_days_iso(day, 7)
    return days
  month_day = rule.get("month_day")
  if not month_day:
    return days
  month = month_of(first)
  while month <= month_of(last):
    day = day_in_month(month, month_day)
    if first <= day <= last:
      days.append(day)
    month = add_months(month, 1)
  return days


def falls_due_on(rule: TaskRuleDays, date: str) -> bool:
  """Whether the rule falls due on `date` (YYYY-MM-DD)."""
  return len(due_dates_between(rule, date, date)) == 1


def same_schedule(a: TaskRuleDays, b: TaskRuleDays) -> bool:
  """Whether two schedules fall due on the same days. Another schedule is another rule."""
  return a["cadence"] == b["cadence"] and a.get("weekday") == b.get("weekday") and a.get("month_day") == b.get("month_day")
