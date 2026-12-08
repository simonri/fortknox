"""What a schedule promises (port of src/lib/cron/schedule.ts): how often a five-field cron expression runs, and so how
long a job may be absent before it counts as missed.

Not a cron parser. The watch job only needs the longest time between two runs, and every expression in the schedule is
built from the same few shapes (a number, a list, a range, a step, a star), which is what this reads. An expression it
cannot read returns None and a unit test fails for it (tests/events/test_cron_schedule.py runs every scheduled job
through it), so a new shape is noticed when it is written, not when its job goes missing.
"""

import re

from api.events.cron.scheduled_jobs import SCHEDULED_JOBS, ScheduledJob

MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS
DAY_MS = 24 * HOUR_MS

_DIGITS = re.compile(r"^\d+$")
_RANGE = re.compile(r"^(\d+)-(\d+)$")


def _js_number(text: str) -> float:
  """`Number(text)` for the step field: '' is 0, anything not a number NaN."""
  stripped = text.strip()
  if stripped == "":
    return 0
  try:
    return float(stripped) if not _DIGITS.match(stripped) else int(stripped)
  except ValueError:
    return float("nan")


def _matches(field: str, lo: int, hi: int) -> list[int] | None:
  """The values of lo..hi one field matches; None when it is not a shape read here."""
  values: list[int] = []
  for part in field.split(","):
    range_text, _, step_text = part.partition("/")
    has_step = "/" in part
    step = _js_number(step_text) if has_step else 1
    if not (isinstance(step, int) or (isinstance(step, float) and step.is_integer())) or step < 1:
      return None
    step = int(step)
    if range_text == "*":
      start, end = lo, hi
    elif _DIGITS.match(range_text):
      start = int(range_text)
      # "5/15" means from 5 to the end, every 15.
      end = hi if has_step else start
    else:
      bounds = _RANGE.match(range_text)
      if not bounds:
        return None
      start, end = int(bounds[1]), int(bounds[2])
    if start < lo or end > hi or start > end:
      return None
    values.extend(range(start, end + 1, step))
  return values or None


def _longest_gap(days: list[int], times: list[int], cycle_days: int) -> int:
  """The longest wait from one run to the next, for runs at these times of day (ms after midnight) on these days of a
  cycle of cycle_days days: the last run of a cycle is followed by the first run of the next."""
  runs = sorted(day * DAY_MS + time for day in days for time in times)
  longest = runs[0] + cycle_days * DAY_MS - runs[-1]
  for i in range(1, len(runs)):
    longest = max(longest, runs[i] - runs[i - 1])
  return longest


def schedule_period_ms(schedule: str) -> int | None:
  """The longest time between two runs of a schedule, in ms: its period when the runs are evenly spaced, and the longest
  wait when they are not (0 2,4 * * * waits 22 hours from 04:00 to 02:00, not its average 12). Day-of-month and
  day-of-week narrow the days it runs on (a month is counted as 31 days, so a monthly job is never called missed a day
  early)."""
  fields = schedule.strip().split()
  if len(fields) != 5:
    return None
  minute, hour, day_of_month, month, day_of_week = fields
  if month != "*":
    return None
  minutes = _matches(minute, 0, 59)
  hours = _matches(hour, 0, 23)
  if minutes is None or hours is None:
    return None
  times = [h * HOUR_MS + m * MINUTE_MS for h in hours for m in minutes]
  if day_of_month != "*" and day_of_week != "*":
    return None
  if day_of_month != "*":
    days = _matches(day_of_month, 1, 31)
    return None if days is None else _longest_gap(days, times, 31)
  if day_of_week != "*":
    days = _matches(day_of_week, 0, 7)
    # 0 and 7 are both Sunday.
    return None if days is None else _longest_gap([day % 7 for day in days], times, 7)
  return _longest_gap([0], times, 1)


def missed_after_ms(schedule: str) -> int | None:
  """How long after its last run a job counts as missed: its period plus a grace of one more period, at least 15
  minutes (a minute job is delivered late or skipped now and then) and at most 3 hours (a daily job that did not run is
  known the same morning, not the next day)."""
  period = schedule_period_ms(schedule)
  if period is None:
    return None
  return period + min(max(period, 15 * MINUTE_MS), 3 * HOUR_MS)


_BY_PATH = {job.path: job for job in SCHEDULED_JOBS}


def scheduled_job_for(path: str) -> ScheduledJob | None:
  """The scheduled job behind a path, when the schedule has it."""
  return _BY_PATH.get(path)


__all__ = ["SCHEDULED_JOBS", "ScheduledJob", "missed_after_ms", "schedule_period_ms", "scheduled_job_for"]
