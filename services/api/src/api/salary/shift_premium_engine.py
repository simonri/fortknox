"""Shift premiums (OB-tillägg and övertid) from worked days and the company's rules (port of
src/lib/salary/shift-premium-engine.ts, ported early by salary.api.01, at f55bc8614 since salary.delta.08).

Boundary rules:
- A worked day with both times uses its exact window; one missing either falls back to 08:00-17:00.
- end_time <= start_time wraps past midnight; both halves are matched separately.
- Every minute is judged on the calendar date it falls on: the weekday, the public-holiday gate of ob_holiday rules
  and the rule's validity. The part of a night shift after midnight is therefore paid under the rule valid the next
  day; its line stays keyed by the shift's work_date.

Amount forms (shift_premium_rules.amount_form):
- percent_of_hourly: hourly wage x premium_percent / 100. The wage is the employee's unless the rule names the
  agreement's own hourly_divisor (full-time månadslön / hourly_divisor, monthly-paid only).
- monthly_divisor: månadslön / monthly_divisor, monthly-paid employees only. OB divides the actual månadslön, övertid
  the full-time one (the agreements raise a part-timer's salary to full time first).
- sek_per_hour: a fixed amount per hour.

Each minute goes to exactly one rule: the higher priority, then the higher rate per hour for this employee, then the
lower rule id. Every line carries the rule as used (basis), stored as salary_line_items.premium_basis. Pure: the
calculation and the settings example call the same function.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from typing import Any

from api.money import round_ore_double, to_double
from api.salary.work_schedule import degree_adjusted_monthly_salary, hourly_divisor
from api.tax import service as tax

MINUTES_PER_DAY = 24 * 60
DEFAULT_SHIFT_START_MIN = 8 * 60
DEFAULT_SHIFT_END_MIN = 17 * 60

OVERTIME_TYPES = ("overtime_50", "overtime_100")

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


@dataclass(frozen=True, slots=True)
class RulePrice:
  """The price of one hour under a rule: rate_per_hour is unrounded (the overlap tie-break), amount_for multiplies
  before it divides, as the agreements state it, and rounds once."""

  rate_per_hour: float
  base: dict[str, Any]
  amount_for: Callable[[float], float]


def _number_or_none(value: Any) -> float | None:
  return None if value is None else to_double(value)


def price_rule(rule: Mapping[str, Any], pay: PremiumPayBasis) -> RulePrice | None:
  """The rule's price for this employee, or None when its form does not apply to the employee's pay (monthly_divisor
  for an hourly-paid employee)."""
  form = rule.get("amount_form") or "percent_of_hourly"
  if form == "sek_per_hour":
    sek = _number_or_none(rule.get("sek_per_hour")) or 0.0
    return RulePrice(sek, {"kind": "none", "amount": None}, lambda hours: round_ore_double(sek * hours))
  if form == "monthly_divisor":
    divisor = _number_or_none(rule.get("monthly_divisor")) or 0.0
    if pay.monthly_salary is None or divisor <= 0:
      return None
    full_time_basis = rule["item_type"] in OVERTIME_TYPES
    salary = pay.monthly_salary.full_time if full_time_basis else pay.monthly_salary.actual
    return RulePrice(
      salary / divisor,
      {"kind": "full_time_monthly_salary" if full_time_basis else "monthly_salary", "amount": salary},
      lambda hours: round_ore_double((salary * hours) / divisor),
    )
  percent = _number_or_none(rule.get("premium_percent")) or 0.0
  agreement_divisor = _number_or_none(rule.get("hourly_divisor")) or 0.0
  if agreement_divisor > 0 and pay.monthly_salary is not None:
    full_time = pay.monthly_salary.full_time
    return RulePrice(
      (full_time / agreement_divisor) * (percent / 100),
      {"kind": "full_time_monthly_salary", "amount": full_time},
      lambda hours: round_ore_double(((full_time * hours) / agreement_divisor) * (percent / 100)),
    )
  hourly = pay.hourly_rate
  return RulePrice(hourly * (percent / 100), {"kind": "hourly_rate", "amount": hourly}, lambda hours: round_ore_double(hourly * hours * (percent / 100)))


@dataclass(frozen=True, slots=True)
class _Segment:
  weekday: int
  start: int
  end: int


@dataclass(frozen=True, slots=True)
class _PricedRule:
  rule: Mapping[str, Any]
  price: RulePrice
  segments: list[_Segment]


def _parse_time_to_minutes(time: str) -> int:
  parts = time.split(":")
  if len(parts) < 2:
    raise ValueError(f"Invalid time format: {time}")
  try:
    h, m = int(parts[0]), int(parts[1])
  except ValueError as e:
    raise ValueError(f"Invalid time format: {time}") from e
  return h * 60 + m


def iso_weekday_from_date(work_date: str) -> int:
  """Mon=1 .. Sun=7."""
  y, m, d = (int(x) for x in work_date.split("-")[:3])
  return date(y, m, d).isoweekday()


def next_iso_date(iso_date: str) -> str:
  y, m, d = (int(x) for x in iso_date.split("-")[:3])
  return (date(y, m, d) + timedelta(days=1)).isoformat()


def _shift_weekday(weekday: int, offset: int) -> int:
  return ((weekday - 1 + offset) % 7 + 7) % 7 + 1


def _shift_segments(shift: Mapping[str, Any]) -> list[tuple[str, _Segment]]:
  """The minutes a shift occupies, each segment with the calendar date it falls on."""
  work_date = shift["work_date"]
  weekday = iso_weekday_from_date(work_date)
  if not shift.get("start_time") or not shift.get("end_time"):
    return [(work_date, _Segment(weekday, DEFAULT_SHIFT_START_MIN, DEFAULT_SHIFT_END_MIN))]
  start = _parse_time_to_minutes(shift["start_time"])
  end = _parse_time_to_minutes(shift["end_time"])
  if end > start:
    return [(work_date, _Segment(weekday, start, end))]
  return [
    (work_date, _Segment(weekday, start, MINUTES_PER_DAY)),
    (next_iso_date(work_date), _Segment(_shift_weekday(weekday, 1), 0, end)),
  ]


def _rule_segments(rule: Mapping[str, Any]) -> list[_Segment]:
  start = _parse_time_to_minutes(rule["start_time"])
  end = _parse_time_to_minutes(rule["end_time"])
  segments: list[_Segment] = []
  for day in rule["day_of_week"]:
    if end > start:
      segments.append(_Segment(day, start, end))
    elif start == end:
      # 00:00-00:00: the whole primary day only.
      segments.append(_Segment(day, 0, MINUTES_PER_DAY))
    else:
      segments.append(_Segment(day, start, MINUTES_PER_DAY))
      segments.append(_Segment(_shift_weekday(day, 1), 0, end))
  return segments


def _applies_to(rule: Mapping[str, Any], employee_id: str) -> bool:
  return bool(rule.get("applies_to_all_employees")) or employee_id in (rule.get("applies_to_employee_ids") or [])


def rule_valid_on(rule: Mapping[str, Any], iso_date: str) -> bool:
  """Valid on `iso_date`: both bounds inclusive, None = open."""
  valid_from, valid_to = rule.get("valid_from"), rule.get("valid_to")
  if valid_from and iso_date < valid_from[:10]:
    return False
  return not (valid_to and iso_date > valid_to[:10])


def _beats(a: _PricedRule, b: _PricedRule) -> bool:
  if a.rule["priority"] != b.rule["priority"]:
    return a.rule["priority"] > b.rule["priority"]
  if a.price.rate_per_hour != b.price.rate_per_hour:
    return a.price.rate_per_hour > b.price.rate_per_hour
  return a.rule["id"] < b.rule["id"]


def _num(value: float) -> float | int:
  return int(value) if float(value).is_integer() else value


def compute_premium_lines(
  *,
  employee_id: str,
  base_hourly_rate: float,
  worked_days: list[dict[str, Any]],
  rules: list[dict[str, Any]],
  monthly_salary: PremiumMonthlySalary | None = None,
) -> list[dict[str, Any]]:
  """The premium lines (itemType, description, workDate, hours, amount, sourceRuleId, basis), sorted by date, type and
  rule id. monthly_salary is None for hourly-paid employees."""
  if not worked_days or not rules:
    return []
  pay = PremiumPayBasis(hourly_rate=base_hourly_rate, monthly_salary=monthly_salary)
  priced: list[_PricedRule] = []
  for rule in rules:
    if not rule.get("is_active") or not _applies_to(rule, employee_id):
      continue
    price = price_rule(rule, pay)
    if price is not None:
      priced.append(_PricedRule(rule, price, _rule_segments(rule)))
  if not priced:
    return []

  # (work date, rule id) -> [winning rule, minutes]
  aggregates: dict[tuple[str, str], tuple[_PricedRule, int]] = {}
  for shift in worked_days:
    if shift["hours"] <= 0:
      continue
    for segment_date, seg in _shift_segments(shift):
      is_holiday = tax.is_swedish_holiday_iso(segment_date)
      candidates: list[tuple[_PricedRule, int, int]] = []
      for candidate in priced:
        if candidate.rule["item_type"] == "ob_holiday" and not is_holiday:
          continue
        if not rule_valid_on(candidate.rule, segment_date):
          continue
        for rule_seg in candidate.segments:
          start, end = max(seg.start, rule_seg.start), min(seg.end, rule_seg.end)
          if rule_seg.weekday == seg.weekday and end > start:
            candidates.append((candidate, start, end))
      if not candidates:
        continue
      ordered = sorted({seg.start, seg.end, *(edge for _, start, end in candidates for edge in (start, end))})
      for sub_start, sub_end in pairwise(ordered):
        winner: _PricedRule | None = None
        for candidate, start, end in candidates:
          if start <= sub_start and end >= sub_end and (winner is None or _beats(candidate, winner)):
            winner = candidate
        if winner is None:
          continue
        key = (shift["work_date"], winner.rule["id"])
        first, minutes = aggregates.get(key, (winner, 0))
        aggregates[key] = (first, minutes + sub_end - sub_start)

  lines: list[dict[str, Any]] = []
  for (work_date, rule_id), (winner, minutes) in aggregates.items():
    hours = round_ore_double(minutes / 60)
    if hours <= 0:
      continue
    rule, price = winner.rule, winner.price
    amount = price.amount_for(hours)
    if amount <= 0:
      continue
    label = rule.get("name") or DEFAULT_DESCRIPTIONS[rule["item_type"]]
    lines.append(
      {
        "itemType": rule["item_type"],
        "description": f"{label} ({work_date}, {_num(hours)} h)",
        "workDate": work_date,
        "hours": _num(hours),
        "amount": _num(amount),
        "sourceRuleId": rule_id,
        "basis": {
          "v": 1,
          "rule_id": rule_id,
          "rule_name": rule.get("name"),
          "item_type": rule["item_type"],
          "amount_form": rule.get("amount_form") or "percent_of_hourly",
          "premium_percent": _number_or_none(rule.get("premium_percent")),
          "monthly_divisor": _number_or_none(rule.get("monthly_divisor")),
          "sek_per_hour": _number_or_none(rule.get("sek_per_hour")),
          "hourly_divisor": _number_or_none(rule.get("hourly_divisor")),
          "valid_from": rule.get("valid_from"),
          "valid_to": rule.get("valid_to"),
          "priority": rule["priority"],
          "base": price.base,
          "rate_per_hour": round_ore_double(price.rate_per_hour),
          "work_date": work_date,
          "hours": _num(hours),
        },
      }
    )
  lines.sort(key=lambda line: (line["workDate"], line["itemType"], line["sourceRuleId"]))
  return lines
