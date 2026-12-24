"""Calendar-day deduction for long leave, policy long_leave = calendar_after_five_workdays (port of
src/lib/salary/calendar-leave.ts, ported early by salary.api.01).

The tjänstemannaavtal convention: an episode of at most five working days deducts per working day at månadslön /
dagdivisor; a longer one per CALENDAR day, intervening weekends included, at round(månadslön × 12 / 365); leave
covering every scheduled day of a whole calendar month deducts exactly the monthly salary times the extent. Episodes
come from the dated rows; rows outside the period only decide an episode's length, the deduction covers the
in-period days. Consecutive working days at the same extent form one episode. Computed on the TS's doubles.
"""

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from api.money import round_ore_double

_DAY = timedelta(days=1)


def _date(iso: str) -> datetime:
  return datetime.strptime(iso[:10], "%Y-%m-%d").replace(tzinfo=UTC)


def _iso(d: datetime) -> str:
  return d.strftime("%Y-%m-%d")


def _is_workday(d: datetime) -> bool:
  return d.weekday() < 5


def _share(hours: Any, hours_per_day: float) -> float:
  return min(1.0, hours / hours_per_day) if isinstance(hours, int | float) and math.isfinite(hours) and hours > 0 else 1.0


def calendar_leave_deduction(
  *,
  monthly_salary: float,
  hours_per_day: float,
  daily_divisor: float,
  period_start: str,
  period_end: str,
  days: list[dict[str, Any]],
  calendar_from_start: bool = False,
) -> float:
  """The deduction for rows of ONE absence type (in-period rows plus the context the caller allows). Sick day 15+
  passes calendar_from_start: the Försäkringskassan period is always priced per calendar day."""
  if not (hours_per_day > 0) or not (daily_divisor > 0) or period_start > period_end:
    raise ValueError("Ogiltig period eller arbetsschema för kalenderdagsavdrag")

  # A window over more than one calendar month is priced month by month, so a full month away still deducts exactly one
  # monthly salary.
  if period_start[:7] != period_end[:7]:
    windows_total = 0.0
    part_start = period_start
    while part_start <= period_end:
      month_end = _iso((_date(f"{part_start[:7]}-01") + timedelta(days=32)).replace(day=1) - _DAY)
      part_end = min(month_end, period_end)
      windows_total += calendar_leave_deduction(
        monthly_salary=monthly_salary,
        hours_per_day=hours_per_day,
        daily_divisor=daily_divisor,
        period_start=part_start,
        period_end=part_end,
        days=days,
        calendar_from_start=calendar_from_start,
      )
      part_start = _iso(_date(part_end) + _DAY)
    return round_ore_double(windows_total)

  # One extent per date: rows on one date add up, capped at a full day; a row without hours is a full day.
  extent_by_date: dict[str, float] = {}
  for row in days:
    share = _share(row["hours"], hours_per_day)
    extent_by_date[row["absence_date"]] = min(1.0, extent_by_date.get(row["absence_date"], 0) + share)
  dates = sorted(extent_by_date)
  if not dates:
    return 0

  # A full calendar month away at one extent deducts the monthly salary.
  scheduled: list[float] = []
  d = _date(period_start)
  end = _date(period_end)
  while d <= end:
    if _is_workday(d):
      scheduled.append(extent_by_date.get(_iso(d), 0))
    d += _DAY
  full_calendar_month = period_start.endswith("-01") and _iso(end + _DAY).endswith("-01") and period_start[:7] == period_end[:7]
  if full_calendar_month and scheduled and scheduled[0] > 0 and all(abs(extent - scheduled[0]) < 1e-8 for extent in scheduled):
    return round_ore_double(monthly_salary * scheduled[0])

  # Episodes: consecutive working days at the same extent.
  episodes: list[list[tuple[str, float]]] = []
  for date in dates:
    extent = extent_by_date[date]
    episode = episodes[-1] if episodes else None
    last = episode[-1] if episode else None
    continuous = last is not None and abs(last[1] - extent) < 1e-8
    if last is not None:
      gap = _date(last[0]) + _DAY
      while gap < _date(date):
        if _is_workday(gap):
          continuous = False
        gap += _DAY
    if continuous and episode is not None:
      episode.append((date, extent))
    else:
      episodes.append([(date, extent)])

  daily_rate = round_ore_double(monthly_salary / daily_divisor)
  calendar_rate = round_ore_double((monthly_salary * 12) / 365)
  deduction = 0.0
  for episode in episodes:
    # An episode counts when its span reaches into the period, even when the period holds only its weekend days.
    if episode[-1][0] < period_start or episode[0][0] > period_end:
      continue
    in_period = [e for e in episode if period_start <= e[0] <= period_end]
    workdays_in_episode = sum(1 for e in episode if _is_workday(_date(e[0])))
    if not calendar_from_start and workdays_in_episode <= 5:
      total = 0.0
      for e in in_period:
        total += e[1]
      deduction += round_ore_double(daily_rate * total)
    else:
      start = max(_date(episode[0][0]), _date(period_start))
      stop = min(_date(episode[-1][0]), _date(period_end))
      calendar_days = (stop - start).days + 1
      deduction += round_ore_double(calendar_rate * calendar_days * episode[0][1])
  return round_ore_double(deduction)
