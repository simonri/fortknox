"""Payroll line items derived from the per-day absence records (port of src/lib/salary/derive-absence-line-items.ts,
ported early by salary.api.01, at f55bc8614 since salary.delta.08).

The bridge between salary_absence_days and the payslip: it walks the dated rows and classifies them by the Swedish
rules, which depend on actual dates.

- Sjuklöneperiod (SjLL): the first fourteen calendar days, counted over the sick spells only, are sjuklön at 80 % of the lost pay (SjLL 6 §), less ONE
  karensavdrag per period of 20 % of an average week's sjuklön, never more than the sjuklön the period yields (a
  short first day carries the rest into the next sick day, across a month boundary too). Day 15+ is
  Försäkringskassan.
- Partial days: a row's hours against the scheduled hours per day weight the deduction; reported day counts stay
  whole days (AGI reports dates, not hours).
- Återinsjuknande: a next sick day within 5 calendar days of the previous period's last day continues it (no new
  karens); on a sparse schedule the window grows to the widest gap between scheduled days.
- Which days count toward the 14 (SjLL 7 §): within a sick spell every calendar day, and a later spell of the same
  period starts where the earlier ones left off; the days back at work in between do not count. A gap ends a spell when
  it holds a scheduled working day without a sick row (back_at_work_between).
- Allmänt högriskskydd: at most 10 karensavdrag per rolling 12 months; the 11th is suppressed.
- VAB and parental leave are split at the 120-date semestergrundande cap (SemL 17 a § första stycket 1 and 3).
- The procentregeln base (SemL 16 b §): the deduction for semesterlönegrundande absence stays out of it
  (is_vacation_basis false: a monthly salary already holds the pay the employee would have had), and the deduction for
  absence that does not qualify (unpaid leave, VAB or parental leave past the cap) lowers it. Hourly pay reports
  qualifyingAbsenceHours, which the engine adds at timlön. The 180-day cap on sick days (17 §) is not tracked.
- Hourly pay has no full salary to deduct from: days 1-14 are PAID at 80 % of timlön × the hours on each sick row, the
  karensavdrag is 20 % of a week's sjuklön at timlön × the weekly hours, and day 15+ and the other leave types deduct
  nothing.

The company conventions (api.salary.calculation_policy) change HOW a day is priced, never WHICH days are sjuklön,
karens or Försäkringskassan. Computed on the TS's doubles; `_r` is its Math.round(x * 100) / 100.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import days_between_iso
from api.common.js_json import js_number
from api.money import js_math_round, to_double
from api.salary.calendar_leave import calendar_leave_deduction
from api.salary.late_days import CALENDAR_PRICED_ABSENCE_TYPES, FRANVARO_ABSENCE_TYPES
from api.salary.line_item_roles import payslip_line_flags
from api.salary.rows import DbResult, attempt, db_message, json_rows
from api.salary.work_schedule import scheduled_hours_per_day
from api.tax import service as tax_service

# SemL 17 a § första stycket: calendar dates that stay semesterlönegrundande, per intjänandeår for VAB (1) and per child
# for parental leave (3), the latter counted per intjänandeår here (no child identity is recorded).
VACATION_BASIS_CAP_DATES = 120


def _r(x: float) -> float:
  return js_math_round(x * 100) / 100


def _add_days(d: str, n: int) -> str:
  return (datetime.strptime(d[:10], "%Y-%m-%d").replace(tzinfo=UTC) + timedelta(days=n)).strftime("%Y-%m-%d")


def _split_at_vacation_basis_cap(rows: list[dict[str, Any]], days_ytd: float) -> list[tuple[list[dict[str, Any]], bool]]:
  """The period's VAB or parental rows split at the 120-date cap, by date position (YTD + index): the qualifying part
  first, empty parts dropped."""
  ordered = sorted(rows, key=lambda d: d["absence_date"])
  room = int(max(0, VACATION_BASIS_CAP_DATES - days_ytd))
  parts = [(ordered[:room], True), (ordered[room:], False)]
  return [p for p in parts if p[0]]


def sjukloneperiod_gap_tolerance(workdays_per_week: Any) -> int:
  """Calendar days two sick rows may lie apart and still be one sjuklöneperiod: the återinsjuknande floor of 5
  (SjLL 7 §), wider on a sparse schedule (8 - workdays per week: 1 d/w gives 7, 2 d/w gives 6)."""
  return max(5, 8 - _workdays_of(workdays_per_week))


def _number(value: Any) -> float:
  """Number(value) for the numbers, nulls and undefined these inputs carry."""
  if value is None:
    return math.nan
  try:
    return to_double(value)
  except (TypeError, ValueError, ArithmeticError):
    return math.nan


def _workdays_of(workdays_per_week: Any) -> int:
  """Whole days per week of a schedule, 1 to 7; a missing or nonsense value is the five-day week."""
  w = _number(workdays_per_week)
  return min(7, math.floor(w)) if w > 0 else 5


def back_at_work_between(previous_sick_date: str, next_sick_date: str, workdays_per_week: Any = None) -> bool:
  """Whether the employee was back at work between two sick rows of one sjuklöneperiod: the gap holds a scheduled
  working day without a sick row. A five-day week is Monday to Friday less Swedish public holidays; any other schedule
  has no weekdays on record, so only a gap wider than two scheduled days can be apart (8 - w) proves one."""
  gap = days_between_iso(previous_sick_date, next_sick_date)
  if gap <= 1:
    return False
  w = _workdays_of(workdays_per_week)
  if w != 5:
    return gap > 8 - w
  between = (_add_days(previous_sick_date, i) for i in range(1, int(gap)))
  return any(datetime.strptime(d, "%Y-%m-%d").weekday() < 5 and not tax_service.is_swedish_holiday_iso(d) for d in between)


def sjukloneperiod_day_index(seg: dict[str, Any], date: str) -> int:
  """The 1-based day of its sjuklöneperiod a sick date is: the calendar days of the earlier spells, then of its own up
  to the date (SjLL 7 §). Days 1-14 are sjuklön, 15 and later Försäkringskassan."""
  used = 0
  for spell in seg["spells"]:
    if date < spell["startDate"]:
      break
    if date <= spell["endDate"]:
      return used + days_between_iso(spell["startDate"], date) + 1
    used += days_between_iso(spell["startDate"], spell["endDate"]) + 1
  return used + 1


def build_sjukloneperioder(sick_dates: list[str], workdays_per_week: Any = None) -> list[dict[str, Any]]:
  """The sorted sick dates merged into sjuklöneperioder: a gap of 1 to the tolerance in calendar days continues the
  period, a wider one starts a new one. Inside a period, a gap spent back at work starts a new sick spell."""
  if not sick_dates:
    return []
  tolerance = sjukloneperiod_gap_tolerance(workdays_per_week)
  ordered = sorted(set(sick_dates))
  segments: list[dict[str, Any]] = []
  start = end = spell_start = ordered[0]
  spells: list[dict[str, str]] = []
  count = 1

  def flush() -> None:
    all_spells = [*spells, {"startDate": spell_start, "endDate": end}]
    segments.append({"startDate": start, "endDate": end, "sickDayCount": count, "spells": all_spells, "isAterinsjuknande": False})

  for date in ordered[1:]:
    gap = days_between_iso(end, date)
    if gap == 0:
      continue
    if 1 <= gap <= tolerance:
      if back_at_work_between(end, date, workdays_per_week):
        spells.append({"startDate": spell_start, "endDate": end})
        spell_start = date
      end = date
      count += 1
      continue
    flush()
    start = end = spell_start = date
    spells = []
    count = 1
  flush()
  return segments


def calculate_vab_deduction(monthly_salary: float, vab_days: float, total_vab_days_this_year: float = 0, daily_divisor: float | None = None) -> dict[str, Any]:
  """VAB (vård av barn): a full daily rate per day, compensated by Försäkringskassan. Semesterlönegrundande for the
  first 120 days of the intjänandeår (SemL 17 a § första stycket 1)."""
  daily_rate = _r(monthly_salary / (21 if daily_divisor is None else daily_divisor))
  deduction = _r(daily_rate * vab_days)
  return {
    "deduction": deduction,
    "semesterGrundande": total_vab_days_this_year + vab_days <= 120,
    "steps": [
      {
        "label": "VAB-avdrag",
        "formula": "dagslön × vab_dagar",
        "input": {"daily_rate": daily_rate, "vab_days": vab_days, "ytd_days": total_vab_days_this_year},
        "output": deduction,
      }
    ],
  }


def calculate_parental_leave_deduction(
  monthly_salary: float, parental_days: float, total_parental_days_this_pregnancy: float = 0, daily_divisor: float | None = None
) -> dict[str, Any]:
  """Föräldraledighet: a full daily rate per day. Semesterlönegrundande for the first 120 days per child (SemL 17 a §
  första stycket 3)."""
  daily_rate = _r(monthly_salary / (21 if daily_divisor is None else daily_divisor))
  deduction = _r(daily_rate * parental_days)
  return {
    "deduction": deduction,
    "semesterGrundande": total_parental_days_this_pregnancy + parental_days <= 120,
    "steps": [
      {
        "label": "Föräldraledigavdrag",
        "formula": "dagslön × föräldradagar",
        "input": {"daily_rate": daily_rate, "parental_days": parental_days},
        "output": deduction,
      }
    ],
  }


class AbsenceInputError(ValueError):
  """An input the derivation cannot price without, named in Swedish for the person running payroll: the calculation
  refuses the run with it rather than pay sick leave as 0 kr."""


def derive_absence_line_items(
  *,
  monthly_salary: float,
  payroll_config: dict[str, Any],
  period_days: list[dict[str, Any]],
  lookback_sick_dates: list[str],
  vab_days_ytd: float,
  parental_days_pregnancy_ytd: float,
  salary_type: str = "monthly",
  hourly_rate: Any = None,
  lookback_sick_days: list[dict[str, Any]] | None = None,
  hours_per_day: Any = None,
  karens_periods_adjustment: float | None = None,
  daily_divisor: float | None = None,
  hours_per_week: Any = None,
  workdays_per_week: Any = None,
  calculation_policy: dict[str, str] | None = None,
  period_start: str | None = None,
  period_end: str | None = None,
  context_days: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
  """`{lineItems, aggregated, flagFkReporting, flagLakarintyg, qualifyingAbsenceHours}` for one employee's period
  (DeriveResult). monthly_salary is the pay absence is deducted from: 0 for hourly pay."""
  line_items: list[dict[str, Any]] = []
  per_day = hours_per_day if _finite_positive(hours_per_day) else scheduled_hours_per_day(hours_per_week, workdays_per_week)
  divisor = 21 if daily_divisor is None else daily_divisor
  adjustment = karens_periods_adjustment or 0

  def day_share(d: dict[str, Any]) -> float:
    hours = d["hours"]
    return min(1, hours / per_day) if _finite_positive(hours) else 1

  def sum_days(rows: list[dict[str, Any]]) -> float:
    total = 0.0
    for d in rows:
      total += day_share(d)
    return total

  hourly_pay = salary_type == "hourly"
  # A row's hours are the hours the employee would have worked that day; the scheduled day stands in for none.
  qualifying_absence_hours = 0.0

  def add_qualifying_hours(rows: list[dict[str, Any]]) -> None:
    nonlocal qualifying_absence_hours
    if not hourly_pay:
      return
    for d in rows:
      hours = _number(d["hours"])
      qualifying_absence_hours += hours if _finite_positive(hours) else per_day

  period_sick_rows = [d for d in period_days if d["absence_type"] == "sick"]
  period_sick_dates = [d["absence_date"] for d in period_sick_rows]
  vab_days = [d for d in period_days if d["absence_type"] == "vab"]
  parental_days = [d for d in period_days if d["absence_type"] == "parental"]
  unpaid_leave_days = [d for d in period_days if d["absence_type"] == "unpaid_leave"]

  policy = calculation_policy or {}
  annual_hourly = policy.get("sick_rate") == "annual_hourly"
  calendar_long_leave = policy.get("long_leave") == "calendar_after_five_workdays"
  if calendar_long_leave and ((5 if workdays_per_week is None else workdays_per_week) != 5 or not period_start or not period_end):
    raise ValueError("Kalenderdagsavdrag kräver femdagarsvecka och en fullständig avvikelseperiod")
  week_hours = hours_per_week if _finite_positive(hours_per_week) else per_day * 5

  def calendar_deduction_for(type_: str, calendar_from_start: bool = False) -> float:
    context = [
      d
      for d in (context_days or [])
      if d["absence_type"] == type_ and (policy.get("leave_context") != "through_deviation_end" or d["absence_date"] <= str(period_end))
    ]
    return calendar_leave_deduction(
      monthly_salary=monthly_salary,
      hours_per_day=per_day,
      daily_divisor=divisor,
      period_start=str(period_start),
      period_end=str(period_end),
      days=[*context, *(d for d in period_days if d["absence_type"] == type_)],
      calendar_from_start=calendar_from_start,
    )

  def allocate_across_parts(total: float, parts: list[tuple[list[dict[str, Any]], bool]]) -> list[float]:
    """One calendar-rate total shared over the 120-date parts by weighted days; the last part takes the öre rest."""
    weights = [sum_days(p[0]) for p in parts]
    weight_sum = 0.0
    for w in weights:
      weight_sum += w
    allocated = 0.0
    out: list[float] = []
    for idx in range(len(parts)):
      if idx == len(parts) - 1:
        out.append(_r(total - allocated))
        continue
      share = _r((total * weights[idx]) / weight_sum) if weight_sum > 0 else 0
      allocated = _r(allocated + share)
      out.append(share)
    return out

  flag_fk_reporting = False
  flag_lakarintyg = False

  if period_sick_dates:
    period_min = period_sick_dates[0]

    hourly_wage = _number(hourly_rate) if hourly_pay else 0.0
    if hourly_pay and not _finite_positive(hourly_wage):
      raise AbsenceInputError("Timlön saknas: sjuklön för en timavlönad beräknas på timlönen. Ange timlön på den anställde och beräkna om.")

    def sick_units(d: dict[str, Any]) -> float:
      """What a sick row is priced in: its share of a scheduled day, or for hourly pay the hours not worked."""
      if not hourly_pay:
        return day_share(d)
      hours = _number(d["hours"])
      if not _finite_positive(hours):
        raise AbsenceInputError(
          f"Sjukdagen {d['absence_date']} saknar timmar: sjuklön för en timavlönad beräknas på de timmar "
          + "den anställde skulle ha arbetat. Registrera sjukfrånvaron med antal timmar och beräkna om."
        )
      return hours

    def sum_sick_units(rows: list[dict[str, Any]]) -> float:
      total = 0.0
      for d in rows:
        total += sick_units(d)
      return total

    add_qualifying_hours(period_sick_rows)

    segments = build_sjukloneperioder([*lookback_sick_dates, *period_sick_dates], workdays_per_week)

    # Allmänt högriskskydd (SjLL 11 §): from the 11th sjuklöneperiod in a rolling 12-month window no karensavdrag.
    # Counted as periods in the lookback window (over-suppression is the softer error).
    max_karens = payroll_config.get("maxKarensavdragPerYear")
    cap = 10 if max_karens is None else max_karens
    cutoff = _add_days(period_min, -365)
    lookback_only_segments = build_sjukloneperioder([d for d in lookback_sick_dates if d >= cutoff], workdays_per_week)
    karens_in_window = len(lookback_only_segments) + adjustment

    sjuklon_rate = to_double(payroll_config["sjuklonRate"])
    karens_factor = to_double(payroll_config["karensavdragFactor"])
    # The weekly rate is schedule-independent; only the DAILY rate scales with the schedule.
    daily_rate = _r(monthly_salary / divisor)
    weekly_rate = _r(monthly_salary * 12 / 52 * sjuklon_rate)
    karens_amount = _r(_r(hourly_wage * week_hours * sjuklon_rate) * karens_factor) if hourly_pay else _r(weekly_rate * karens_factor)
    # sick_rate = annual_hourly: timlön = månadslön × 12 / (52 × veckoarbetstid), sjuklön per timme its 80 %.
    derived_hourly_rate = _r((monthly_salary * 12) / (52 * week_hours))
    sick_hourly_rate = _r(derived_hourly_rate * sjuklon_rate)

    def lost_pay_for(day_count: float) -> float:
      return _r(derived_hourly_rate * day_count * per_day) if annual_hourly else _r(daily_rate * day_count)

    def sick_pay_for(units: float) -> float:
      if hourly_pay:
        return _r(hourly_wage * sjuklon_rate * units)
      return _r(sick_hourly_rate * units * per_day) if annual_hourly else _r(daily_rate * sjuklon_rate * units)

    lookback_sick_rows = (
      lookback_sick_days if lookback_sick_days is not None else [{"absence_date": d, "absence_type": "sick", "hours": per_day} for d in lookback_sick_dates]
    )

    day2_14_total = 0.0
    day2_14_dates = 0
    day15_plus_total = 0.0
    for seg in segments:
      # A segment of lookback days alone was priced by an earlier run.
      if not any(seg["startDate"] <= d <= seg["endDate"] for d in period_sick_dates):
        continue
      # The segment's days an earlier run already priced.
      prior_sick_rows = [d for d in lookback_sick_rows if seg["startDate"] <= d["absence_date"] <= seg["endDate"]]
      starts_in_period = not prior_sick_rows

      # One karensavdrag per sjuklöneperiod (SjLL 6 §), never larger than its sjuklön; the part a short first day
      # cannot absorb continues on the following sick days, also in the next pay period.
      period_days_in_sjuklon = sum_sick_units(
        [d for d in period_sick_rows if seg["startDate"] <= d["absence_date"] <= seg["endDate"] and sjukloneperiod_day_index(seg, d["absence_date"]) <= 14]
      )
      prior_days_in_sjuklon = sum_sick_units([d for d in prior_sick_rows if sjukloneperiod_day_index(seg, d["absence_date"]) <= 14])
      if starts_in_period:
        karens_eligible = karens_in_window < cap
      else:
        prior_index = next((i for i, s in enumerate(lookback_only_segments) if s["startDate"] == seg["startDate"]), -1)
        karens_eligible = prior_index >= 0 and prior_index + adjustment < cap
      karens_remaining = _r(max(0, karens_amount - sick_pay_for(prior_days_in_sjuklon)))
      karens_now = _r(min(karens_remaining, sick_pay_for(period_days_in_sjuklon)))
      if karens_eligible and karens_now > 0:
        line_items.append(
          {
            "item_type": "sick_karens",
            # Hourly pay names the weekly hours the average week rests on.
            "description": f"Karensavdrag ({seg['startDate']}, {js_number(week_hours)} tim/vecka)" if hourly_pay else f"Karensavdrag ({seg['startDate']})",
            "quantity": 1,
            "amount": -karens_now,
            **payslip_line_flags("sick_karens"),
          }
        )
      # Suppressed by högriskskydd or not, the period counts toward the window.
      if starts_in_period:
        karens_in_window += 1

      for row in period_sick_rows:
        d = row["absence_date"]
        if d < seg["startDate"] or d > seg["endDate"]:
          continue
        seg_day_index = sjukloneperiod_day_index(seg, d)
        if seg_day_index <= 14:
          day2_14_total += sick_units(row)
          day2_14_dates += 1
          if seg_day_index >= 8:
            flag_lakarintyg = True
        else:
          day15_plus_total += day_share(row)
          flag_fk_reporting = True

    if day2_14_total > 0 and hourly_pay:
      # 80 % of the lost hours is paid; nothing is deducted, the hours were never in base pay. quantity is hours.
      line_items.append(
        {
          "item_type": "sick_day2_14",
          "description": f"Sjuklön dag 1-14 ({day2_14_dates} dagar, {js_number(_r(day2_14_total))} tim)",
          "quantity": _r(day2_14_total),
          "amount": sick_pay_for(day2_14_total),
          **payslip_line_flags("sick_day2_14"),
        }
      )
    elif day2_14_total > 0:
      lost_pay = lost_pay_for(day2_14_total)
      sjuklon = sick_pay_for(day2_14_total)
      line_items.append(
        {
          # item_type kept for schema and report compatibility; the row covers days 1-14.
          "item_type": "sick_day2_14",
          "description": f"Sjuklön dag 1-14 ({js_number(_r(day2_14_total))} dagar)",
          "quantity": _r(day2_14_total),
          "amount": -_r(lost_pay - sjuklon),
          **payslip_line_flags("sick_day2_14"),
        }
      )

    # Hourly pay: Försäkringskassan's phase has no full salary to take back, so no row (the reporting flag stands).
    if day15_plus_total > 0 and not hourly_pay:
      if calendar_long_leave:
        fk_rows = [
          d
          for d in [*lookback_sick_rows, *period_sick_rows]
          if any(seg["startDate"] <= d["absence_date"] <= seg["endDate"] and sjukloneperiod_day_index(seg, d["absence_date"]) > 14 for seg in segments)
        ]
        lost_pay = calendar_leave_deduction(
          monthly_salary=monthly_salary,
          hours_per_day=per_day,
          daily_divisor=divisor,
          period_start=str(period_start),
          period_end=str(period_end),
          days=fk_rows,
          calendar_from_start=True,
        )
      else:
        lost_pay = _r(daily_rate * day15_plus_total)
      line_items.append(
        {
          "item_type": "sick_day15_plus",
          "description": f"Sjukfrånvaro dag 15+ (FK) ({js_number(_r(day15_plus_total))} dagar)",
          "quantity": _r(day15_plus_total),
          # Employer pays nothing: the full daily rate is deducted.
          "amount": -lost_pay,
          **payslip_line_flags("sick_day15_plus"),
        }
      )

  def vacation_basis_suffix(qualifies: bool) -> str:
    return "" if qualifies else ", ej semestergrundande"

  # VAB: 120 calendar dates per intjänandeår are semestergrundande (SemL 17 a §); split by date, deducted by
  # hours. The deduction enters the base only past the cap.
  if vab_days:
    for rows, qualifies in _split_at_vacation_basis_cap(vab_days, vab_days_ytd):
      if qualifies:
        add_qualifying_hours(rows)
      equivalent = sum_days(rows)
      vab = calculate_vab_deduction(monthly_salary, equivalent, vab_days_ytd, daily_divisor)
      line_items.append(
        {
          "item_type": "vab",
          "description": f"VAB ({len(rows)} dagar{vacation_basis_suffix(qualifies)})",
          "quantity": _r(equivalent),
          "amount": -vab["deduction"],
          **payslip_line_flags("vab"),
          "is_vacation_basis": not qualifies,
        }
      )

  # Parental leave: 120 dates per child (SemL 17 a §). Under the calendar convention the episode is priced as a
  # whole and shared over the parts by weighted days.
  if parental_days:
    parts = _split_at_vacation_basis_cap(parental_days, parental_days_pregnancy_ytd)
    calendar_parental = allocate_across_parts(calendar_deduction_for("parental"), parts) if calendar_long_leave else None
    for idx, (rows, qualifies) in enumerate(parts):
      if qualifies:
        add_qualifying_hours(rows)
      equivalent = sum_days(rows)
      parental = calculate_parental_leave_deduction(monthly_salary, equivalent, parental_days_pregnancy_ytd, daily_divisor)
      line_items.append(
        {
          "item_type": "parental_leave",
          "description": f"Föräldraledighet ({len(rows)} dagar{vacation_basis_suffix(qualifies)})",
          "quantity": _r(equivalent),
          "amount": -(calendar_parental[idx] if calendar_parental else parental["deduction"]),
          **payslip_line_flags("parental_leave"),
          "is_vacation_basis": not qualifies,
        }
      )

  # Unpaid leave (tjänstledighet utan lön): one daily rate per day. Not semesterlönegrundande, so the pay never
  # earned lowers the procentregeln base.
  if unpaid_leave_days:
    unpaid_daily_rate = _r(monthly_salary / divisor)
    equivalent = sum_days(unpaid_leave_days)
    deduction = calendar_deduction_for("unpaid_leave") if calendar_long_leave else _r(unpaid_daily_rate * equivalent)
    line_items.append(
      {
        "item_type": "unpaid_leave",
        "description": f"Tjänstledighet utan lön ({len(unpaid_leave_days)} dagar)",
        "quantity": _r(equivalent),
        "amount": -deduction,
        **payslip_line_flags("unpaid_leave"),
      }
    )

  return {
    "lineItems": line_items,
    "aggregated": {
      "sickDays": len(period_sick_dates),
      "vabDays": len(vab_days),
      "parentalDays": len(parental_days),
      "unpaidLeaveDays": len(unpaid_leave_days),
    },
    "flagFkReporting": flag_fk_reporting,
    "flagLakarintyg": flag_lakarintyg,
    "qualifyingAbsenceHours": _r(qualifying_absence_hours),
  }


def _finite_positive(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value > 0


class AbsenceLoadError(Exception):
  pass


@dataclass(slots=True)
class EmployeeAbsenceRows:
  """One employee's absence rows, as a salary calculation reads them.

  period_days are the rows the run deducts, by date: its window's own rows and its late_days (rows from an earlier,
  already paid or declared period carried to this run, api.salary.late_days). context_days lie within a month either
  side of the window (calendar convention only), lookback_sick_days in the 365 days before it; the two counts run from
  the start of the intjänandeår to the window start."""

  period_days: list[dict[str, Any]] = field(default_factory=list)
  late_days: list[dict[str, Any]] = field(default_factory=list)
  context_days: list[dict[str, Any]] = field(default_factory=list)
  lookback_sick_days: list[dict[str, Any]] = field(default_factory=list)
  vab_days_ytd: int = 0
  parental_days_pregnancy_ytd: int = 0


def _absence_day(row: dict[str, Any]) -> dict[str, Any]:
  return {"absence_date": row["absence_date"], "absence_type": row["absence_type"], "hours": row["hours"]}


async def load_run_absence(
  session: AsyncSession,
  *,
  company_id: Any,
  employee_ids: Sequence[str],
  period_start: str,
  period_end: str,
  with_context: bool,
  reader_run_ids: Sequence[str],
  earning_year_start: str | None = None,
) -> dict[str, EmployeeAbsenceRows]:
  """The absence rows of every employee on a run in four reads: the deviation window (a month wider on each side
  `with_context`), the late days carried to `reader_run_ids` (the run and the runs it corrects), the 365-day sick
  lookback and the intjänandeår's VAB and parental dates before the window (SemL 17 a §; 1 January when no
  earning_year_start is given).

  A row carried to another run is never one of this window's days. A row carried here is deducted here whatever its
  date, so it is left out of the lookback and the year to date; one carried elsewhere still counts there. A failed
  window, late-day or lookback read raises; a failed year-to-date read counts as no earlier dates."""
  by_employee: dict[str, EmployeeAbsenceRows] = {}
  if not employee_ids:
    return by_employee

  def for_employee(row: dict[str, Any]) -> EmployeeAbsenceRows:
    return by_employee.setdefault(row["employee_id"], EmployeeAbsenceRows())

  def carried_here(row: dict[str, Any]) -> bool:
    return bool(row["carried_to_run_id"]) and row["carried_to_run_id"] in reader_run_ids

  async def read(where: str, **params: Any) -> DbResult:
    return await attempt(
      session,
      "SELECT employee_id, absence_date, absence_type, hours, carried_to_run_id FROM salary_absence_days "
      + f"WHERE company_id = :c AND {where} ORDER BY employee_id, absence_date, absence_type",
      {"c": company_id, **params},
    )

  async def read_or_raise(label: str, where: str, **params: Any) -> list[dict[str, Any]]:
    result = await read(where, **params)
    if result.error is not None:
      raise AbsenceLoadError(f"{label}: {db_message(result.error)}")
    return json_rows(result)

  on_roster = "employee_id = ANY(CAST(CAST(:e AS text[]) AS uuid[]))"
  before = "absence_date >= CAST(:s AS text)::date AND absence_date < CAST(:t AS text)::date"
  employees = list(employee_ids)
  window_rows = await read_or_raise(
    "Failed to load absence days",
    f"{on_roster} AND absence_date >= CAST(:s AS text)::date AND absence_date <= CAST(:t AS text)::date",
    e=employees,
    s=_add_days(period_start, -31) if with_context else period_start,
    t=_add_days(period_end, 31) if with_context else period_end,
  )
  # Every employee's, not only the roster's: a day carried here for an employee no longer on the run has no other
  # reader, and the calculation refuses it by name.
  late_rows = await read_or_raise(
    "Failed to load late absence days", "carried_to_run_id = ANY(CAST(CAST(:runs AS text[]) AS uuid[]))", runs=list(reader_run_ids)
  )
  lookback_rows = await read_or_raise(
    "Failed to load absence lookback", f"{on_roster} AND absence_type = 'sick' AND {before}", e=employees, s=_add_days(period_start, -365), t=period_start
  )
  ytd = await read(
    f"{on_roster} AND absence_type IN ('vab', 'parental') AND {before}", e=employees, s=earning_year_start or f"{period_start[:4]}-01-01", t=period_start
  )

  for row in window_rows:
    # A late day of this run arrives with the late read; one carried to another run is only context outside the window.
    if carried_here(row):
      continue
    rows = for_employee(row)
    if not period_start <= row["absence_date"] <= period_end:
      rows.context_days.append(_absence_day(row))
    elif not row["carried_to_run_id"]:
      rows.period_days.append(_absence_day(row))
  for row in late_rows:
    rows = for_employee(row)
    rows.period_days.append(_absence_day(row))
    rows.late_days.append(_absence_day(row))
  for rows in by_employee.values():
    rows.period_days.sort(key=lambda d: (d["absence_date"], d["absence_type"]))
  for row in lookback_rows:
    if not carried_here(row):
      for_employee(row).lookback_sick_days.append(_absence_day(row))
  for row in json_rows(ytd):
    if carried_here(row):
      continue
    if row["absence_type"] == "vab":
      for_employee(row).vab_days_ytd += 1
    else:
      for_employee(row).parental_days_pregnancy_ytd += 1
  return by_employee


def late_absence_refusal(
  rows: EmployeeAbsenceRows, *, calendar_long_leave: bool, workdays_per_week: Any = None, no_deduction: Literal["hourly", "no_salary"] | None = None
) -> str | None:
  """Why the late days among `rows` cannot be priced as the run's own days, in Swedish for the person running payroll,
  or None when they can:

  - the calendar convention prices an episode from its full length within one window, which an earlier day cannot join;
  - a late VAB or parental day the run deducts nothing for (`no_deduction`: hourly pay, or no monthly salary) would
    file a frånvarouppgift for a pay it did not affect;
  - a late sick day before a sick day an earlier run already priced in the same sjuklöneperiod: that run decided
    karensavdrag and day numbers without it."""
  if not rows.late_days:
    return None

  def span(types: Sequence[str]) -> str | None:
    dates = sorted({d["absence_date"] for d in rows.late_days if d["absence_type"] in types})
    if not dates:
      return None
    return f"{dates[0]} till {dates[-1]}" if len(dates) > 1 else dates[0]

  if calendar_long_leave and (priced := span(CALENDAR_PRICED_ABSENCE_TYPES)):
    return (
      f"Frånvaro från en tidigare period ({priced}) "
      + "kan inte räknas i den här körningen när företaget drar lång frånvaro per kalenderdag. "
      + "Ta bort de sena dagarna och lägg in avdraget som en egen rad på lönebeskedet."
    )
  if no_deduction and (reported := span(FRANVARO_ABSENCE_TYPES)):
    return (
      f"VAB och föräldraledighet från en tidigare period ({reported}) "
      + f"drar inget från lönen i den här körningen, eftersom {'den anställde har timlön' if no_deduction == 'hourly' else 'månadslönen är 0 kr'}. "
      + "En frånvarouppgift lämnas bara för en lön som frånvaron påverkar: ta bort de sena dagarna från körningen."
    )
  late_sick = sorted(d["absence_date"] for d in rows.late_days if d["absence_type"] == "sick")
  if not late_sick:
    return None
  priced_sick = sorted(d["absence_date"] for d in rows.lookback_sick_days)
  period_sick = [d["absence_date"] for d in rows.period_days if d["absence_type"] == "sick"]
  for segment in build_sjukloneperioder([*priced_sick, *period_sick], workdays_per_week):
    first_late = next((d for d in late_sick if segment["startDate"] <= d <= segment["endDate"]), None)
    if first_late is None:
      continue
    priced_after = next((d for d in priced_sick if first_late < d <= segment["endDate"]), None)
    if priced_after is not None:
      return (
        f"Sjukdagen {first_late} är registrerad i efterhand men ligger före sjukdagen {priced_after} "
        + "i samma sjuklöneperiod, som en tidigare lönekörning redan har räknat. Karensavdrag och sjuklön för "
        + "perioden kan då inte räknas om här: ta bort den sena dagen och lägg in skillnaden som en egen rad på lönebeskedet."
      )
  return None


def derive_employee_absence(
  rows: EmployeeAbsenceRows | None,
  *,
  monthly_salary: float,
  payroll_config: dict[str, Any],
  period_start: str,
  period_end: str,
  salary_type: str = "monthly",
  hourly_rate: Any = None,
  karens_periods_adjustment: float | None = None,
  daily_divisor: float | None = None,
  hours_per_day: Any = None,
  hours_per_week: Any = None,
  workdays_per_week: Any = None,
  calculation_policy: dict[str, str] | None = None,
) -> dict[str, Any]:
  """One employee's absence lines from the rows load_run_absence read (none: nothing derived). Late days are priced as
  the run's own; the ones that cannot be raise an AbsenceInputError naming them."""
  rows = rows or EmployeeAbsenceRows()
  refusal = late_absence_refusal(
    rows,
    calendar_long_leave=(calculation_policy or {}).get("long_leave") == "calendar_after_five_workdays",
    workdays_per_week=workdays_per_week,
    no_deduction="hourly" if salary_type == "hourly" else None if monthly_salary > 0 else "no_salary",
  )
  if refusal:
    raise AbsenceInputError(refusal)
  return derive_absence_line_items(
    monthly_salary=monthly_salary,
    salary_type=salary_type,
    hourly_rate=hourly_rate,
    payroll_config=payroll_config,
    period_days=rows.period_days,
    lookback_sick_dates=[d["absence_date"] for d in rows.lookback_sick_days],
    lookback_sick_days=rows.lookback_sick_days,
    vab_days_ytd=rows.vab_days_ytd,
    parental_days_pregnancy_ytd=rows.parental_days_pregnancy_ytd,
    karens_periods_adjustment=karens_periods_adjustment,
    daily_divisor=daily_divisor,
    hours_per_day=hours_per_day,
    hours_per_week=hours_per_week,
    workdays_per_week=workdays_per_week,
    calculation_policy=calculation_policy,
    period_start=period_start,
    period_end=period_end,
    context_days=rows.context_days,
  )
