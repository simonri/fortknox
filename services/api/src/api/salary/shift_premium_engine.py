"""Shift premiums (OB-tillägg and övertid) from worked days and the company's rules (port of
src/lib/salary/shift-premium-engine.ts, ported early by salary.api.01).

Each worked day is cut into minute segments (an overnight shift spills into the next weekday); every sub-interval is
won by the applicable rule with the highest priority, then premium percent. A day without both times falls back to
08:00-17:00. Amounts are baseHourlyRate x hours x premium_percent / 100, rounded to öre as the TS did.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from api.money import js_round2, round_ore_double, to_double
from api.salary.work_schedule import degree_adjusted_monthly_salary, hourly_divisor
from api.tax import service as tax

MINUTES_PER_DAY = 24 * 60
DEFAULT_SHIFT_START_MIN = 8 * 60
DEFAULT_SHIFT_END_MIN = 17 * 60

DEFAULT_DESCRIPTIONS = {
  "overtime_50": "Övertid 50 %",
  "overtime_100": "Övertid 100 %",
  "ob_weekday_evening": "OB vardag kväll",
  "ob_weekend": "OB helg",
  "ob_night": "OB natt",
  "ob_holiday": "OB helgdag",
}


@dataclass(frozen=True, slots=True)
class PremiumMonthlySalary:
  full_time: float
  actual: float


@dataclass(frozen=True, slots=True)
class PremiumPayBasis:
  """What an employee's premiums are priced from. monthly_salary (the divisor forms' base) is None for hourly pay."""

  hourly_rate: float
  monthly_salary: PremiumMonthlySalary | None = None


def premium_pay_basis(emp: Mapping[str, Any]) -> PremiumPayBasis:
  """Hourly-paid: the stored hourly_rate, no månadslön. Monthly-paid: the degree-adjusted monthly salary over
  hourly_divisor(hours_per_week) (173 at 40 h), plus the full-time and the actual månadslön. monthly_salary is the
  full-time salary and hours_per_week the part-time schedule, so the raw column over the part-time divisor would price
  a 10 % employee's hour ten times too high."""
  if emp["salary_type"] == "hourly":
    return PremiumPayBasis(hourly_rate=to_double(emp.get("hourly_rate") or 0))
  full_time = to_double(emp.get("monthly_salary") or 0)
  actual = degree_adjusted_monthly_salary(full_time, emp.get("employment_degree"))
  return PremiumPayBasis(
    hourly_rate=round_ore_double(actual / hourly_divisor(emp.get("hours_per_week"))) if actual > 0 else 0,
    monthly_salary=PremiumMonthlySalary(full_time=full_time, actual=actual),
  )


def _r(x: float) -> float:
  return float(js_round2(x))


def _parse_time_to_minutes(time: str) -> int:
  parts = time.split(":")
  if len(parts) < 2:
    raise ValueError(f"Invalid time format: {time}")
  try:
    h, m = int(parts[0]), int(parts[1])
  except ValueError as e:
    raise ValueError(f"Invalid time format: {time}") from e
  return h * 60 + m


def _iso_weekday(work_date: str) -> int:
  """Mon=1 .. Sun=7."""
  y, m, d = (int(x) for x in work_date.split("-")[:3])
  return date(y, m, d).isoweekday()


def _shift_weekday(weekday: int, offset: int) -> int:
  return ((weekday - 1 + offset) % 7 + 7) % 7 + 1


def _shift_segments(shift: dict[str, Any]) -> list[tuple[int, int, int]]:
  base = _iso_weekday(shift["work_date"])
  if not shift.get("start_time") or not shift.get("end_time"):
    return [(base, DEFAULT_SHIFT_START_MIN, DEFAULT_SHIFT_END_MIN)]
  start = _parse_time_to_minutes(shift["start_time"])
  end = _parse_time_to_minutes(shift["end_time"])
  if end > start:
    return [(base, start, end)]
  return [(base, start, MINUTES_PER_DAY), (_shift_weekday(base, 1), 0, end)]


def _rule_segments(rule: dict[str, Any]) -> list[tuple[int, int, int]]:
  start = _parse_time_to_minutes(rule["start_time"])
  end = _parse_time_to_minutes(rule["end_time"])
  segments: list[tuple[int, int, int]] = []
  for day in rule["day_of_week"]:
    if end > start:
      segments.append((day, start, end))
    elif start == end:
      segments.append((day, 0, MINUTES_PER_DAY))
    else:
      segments.append((day, start, MINUTES_PER_DAY))
      segments.append((_shift_weekday(day, 1), 0, end))
  return segments


def _applies_to(rule: dict[str, Any], employee_id: str) -> bool:
  return bool(rule.get("applies_to_all_employees")) or employee_id in (rule.get("applies_to_employee_ids") or [])


def _score(rule: dict[str, Any]) -> float:
  return rule["priority"] * 1_000_000 + rule["premium_percent"]


def _num(value: float) -> float | int:
  return int(value) if float(value).is_integer() else value


def compute_premium_lines(*, employee_id: str, base_hourly_rate: float, worked_days: list[dict[str, Any]], rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The premium lines (itemType, description, workDate, hours, amount, sourceRuleId), sorted by date then type."""
  if base_hourly_rate <= 0 or not worked_days or not rules:
    return []
  applicable = [rule for rule in rules if rule.get("is_active") and _applies_to(rule, employee_id)]
  if not applicable:
    return []

  aggregates: dict[str, dict[str, Any]] = {}
  for shift in worked_days:
    if shift["hours"] <= 0:
      continue
    is_holiday = tax.is_swedish_holiday_iso(shift["work_date"])
    for weekday, seg_start, seg_end in _shift_segments(shift):
      candidates: list[tuple[dict[str, Any], int, int]] = []
      for rule in applicable:
        if rule["item_type"] == "ob_holiday" and not is_holiday:
          continue
        for rule_day, rule_start, rule_end in _rule_segments(rule):
          if rule_day != weekday:
            continue
          start, end = max(seg_start, rule_start), min(seg_end, rule_end)
          if end <= start:
            continue
          candidates.append((rule, start, end))
      if not candidates:
        continue
      boundaries = {seg_start, seg_end}
      for _, start, end in candidates:
        boundaries.update((start, end))
      ordered = sorted(boundaries)
      for i in range(len(ordered) - 1):
        sub_start, sub_end = ordered[i], ordered[i + 1]
        if sub_end <= sub_start or sub_start < seg_start or sub_end > seg_end:
          continue
        winner: dict[str, Any] | None = None
        for rule, start, end in candidates:
          if start > sub_start or end < sub_end:
            continue
          if winner is None or _score(rule) > _score(winner):
            winner = rule
        if winner is None:
          continue
        key = f"{shift['work_date']}::{winner['id']}"
        if key in aggregates:
          aggregates[key]["minutes"] += sub_end - sub_start
        else:
          aggregates[key] = {"rule": winner, "workDate": shift["work_date"], "minutes": sub_end - sub_start}

  lines: list[dict[str, Any]] = []
  for agg in aggregates.values():
    hours = _r(agg["minutes"] / 60)
    if hours <= 0:
      continue
    rule = agg["rule"]
    amount = _r(base_hourly_rate * hours * (rule["premium_percent"] / 100))
    if amount <= 0:
      continue
    label = rule.get("name") or DEFAULT_DESCRIPTIONS[rule["item_type"]]
    lines.append(
      {
        "itemType": rule["item_type"],
        "description": f"{label} ({agg['workDate']}, {_num(hours)} h)",
        "workDate": agg["workDate"],
        "hours": _num(hours),
        "amount": _num(amount),
        "sourceRuleId": rule["id"],
      }
    )
  lines.sort(key=lambda line: (line["workDate"], line["itemType"]))
  return lines
