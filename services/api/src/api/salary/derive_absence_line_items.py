"""Payroll line items derived from the per-day absence records (port of src/lib/salary/derive-absence-line-items.ts,
ported early by salary.api.01).

The bridge between salary_absence_days and the payslip: it walks the dated rows and classifies them by the Swedish
rules, which depend on actual dates.

- Sjuklöneperiod (SjLL): first sick day to calendar day 14 is sjuklön at 80 % of the lost pay (SjLL 6 §), less ONE
  karensavdrag per period of 20 % of an average week's sjuklön, never more than the sjuklön the period yields (a
  short first day carries the rest into the next sick day, across a month boundary too). Day 15+ is
  Försäkringskassan.
- Partial days: a row's hours against the scheduled hours per day weight the deduction; reported day counts stay
  whole days (AGI reports dates, not hours).
- Återinsjuknande: a next sick day within 5 calendar days of the previous period's last day continues it (no new
  karens); on a sparse schedule the window grows to the widest gap between scheduled days.
- Allmänt högriskskydd: at most 10 karensavdrag per rolling 12 months; the 11th is suppressed.
- VAB and parental leave are split at the 120-date semestergrundande cap (SemL 17 §, 17 a §).

The company conventions (api.salary.calculation_policy) change HOW a day is priced, never WHICH days are sjuklön,
karens or Försäkringskassan. Computed on the TS's doubles; `_r` is its Math.round(x * 100) / 100.
"""

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import days_between_iso
from api.common.js_json import js_number
from api.money import js_math_round, to_double
from api.salary.absence_calculator import calculate_parental_leave_deduction, calculate_vab_deduction
from api.salary.calendar_leave import calendar_leave_deduction
from api.salary.rows import attempt, db_message

# SemL 17 § (VAB) and 17 a § (parental leave): calendar dates per intjänandeår, respectively per pregnancy, that
# stay semesterlönegrundande.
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
  w = _number(workdays_per_week)
  days = min(7, math.floor(w)) if w > 0 else 5
  return max(5, 8 - days)


def _number(value: Any) -> float:
  """Number(value) for the numbers, nulls and undefined these inputs carry."""
  if value is None:
    return math.nan
  try:
    return to_double(value)
  except (TypeError, ValueError, ArithmeticError):
    return math.nan


def build_sjukloneperioder(sick_dates: list[str], workdays_per_week: Any = None) -> list[dict[str, Any]]:
  """The sorted sick dates merged into sjuklöneperioder: a gap of 1 to the tolerance in calendar days continues the
  period, a wider one starts a new one."""
  if not sick_dates:
    return []
  tolerance = sjukloneperiod_gap_tolerance(workdays_per_week)
  ordered = sorted(set(sick_dates))
  segments: list[dict[str, Any]] = []
  start = end = ordered[0]
  count = 1
  for date in ordered[1:]:
    gap = days_between_iso(end, date)
    if gap == 0:
      continue
    if 1 <= gap <= tolerance:
      end = date
      count += 1
      continue
    segments.append({"startDate": start, "endDate": end, "sickDayCount": count, "isAterinsjuknande": False})
    start = end = date
    count = 1
  segments.append({"startDate": start, "endDate": end, "sickDayCount": count, "isAterinsjuknande": False})
  return segments


def derive_absence_line_items(
  *,
  monthly_salary: float,
  payroll_config: dict[str, Any],
  period_days: list[dict[str, Any]],
  lookback_sick_dates: list[str],
  vab_days_ytd: float,
  parental_days_pregnancy_ytd: float,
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
  """`{lineItems, aggregated, flagFkReporting, flagLakarintyg}` for one employee's period (DeriveResult)."""
  line_items: list[dict[str, Any]] = []
  per_day = hours_per_day if _finite_positive(hours_per_day) else 8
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
    karens_amount = _r(weekly_rate * karens_factor)
    # sick_rate = annual_hourly: timlön = månadslön × 12 / (52 × veckoarbetstid), sjuklön per timme its 80 %.
    hourly_rate = _r((monthly_salary * 12) / (52 * week_hours))
    sick_hourly_rate = _r(hourly_rate * sjuklon_rate)

    def lost_pay_for(day_count: float) -> float:
      return _r(hourly_rate * day_count * per_day) if annual_hourly else _r(daily_rate * day_count)

    def sick_pay_for(day_count: float) -> float:
      return _r(sick_hourly_rate * day_count * per_day) if annual_hourly else _r(daily_rate * sjuklon_rate * day_count)

    lookback_sick_rows = (
      lookback_sick_days if lookback_sick_days is not None else [{"absence_date": d, "absence_type": "sick", "hours": per_day} for d in lookback_sick_dates]
    )

    day2_14_total = 0.0
    day15_plus_total = 0.0
    for seg in segments:
      if seg["endDate"] < period_min:
        continue
      if seg["startDate"] > period_sick_dates[-1]:
        continue
      starts_in_period = seg["startDate"] >= period_min

      # One karensavdrag per sjuklöneperiod (SjLL 6 §), never larger than its sjuklön; the part a short first day
      # cannot absorb continues on the following sick days, also in the next pay period.
      period_days_in_sjuklon = sum_days(
        [d for d in period_sick_rows if seg["startDate"] <= d["absence_date"] <= seg["endDate"] and days_between_iso(seg["startDate"], d["absence_date"]) < 14]
      )
      prior_days_in_sjuklon = sum_days(
        [
          d
          for d in lookback_sick_rows
          if d["absence_date"] >= seg["startDate"] and d["absence_date"] < period_min and days_between_iso(seg["startDate"], d["absence_date"]) < 14
        ]
      )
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
            "description": f"Karensavdrag ({seg['startDate']})",
            "quantity": 1,
            "amount": -karens_now,
            "is_taxable": True,
            "is_avgift_basis": True,
            "is_vacation_basis": False,
            "is_gross_deduction": True,
          }
        )
      # Suppressed by högriskskydd or not, the period counts toward the window.
      if starts_in_period:
        karens_in_window += 1

      for row in period_sick_rows:
        d = row["absence_date"]
        if d < seg["startDate"] or d > seg["endDate"]:
          continue
        seg_day_index = days_between_iso(seg["startDate"], d) + 1
        if seg_day_index <= 14:
          day2_14_total += day_share(row)
          if seg_day_index >= 8:
            flag_lakarintyg = True
        else:
          day15_plus_total += day_share(row)
          flag_fk_reporting = True

    if day2_14_total > 0:
      lost_pay = lost_pay_for(day2_14_total)
      sjuklon = sick_pay_for(day2_14_total)
      line_items.append(
        {
          # item_type kept for schema and report compatibility; the row covers days 1-14.
          "item_type": "sick_day2_14",
          "description": f"Sjuklön dag 1-14 ({js_number(_r(day2_14_total))} dagar)",
          "quantity": _r(day2_14_total),
          "amount": -_r(lost_pay - sjuklon),
          "is_taxable": True,
          "is_avgift_basis": True,
          "is_vacation_basis": True,
          "is_gross_deduction": True,
        }
      )

    if day15_plus_total > 0:
      if calendar_long_leave:
        fk_rows = [
          d
          for d in [*lookback_sick_rows, *period_sick_rows]
          if any(seg["startDate"] <= d["absence_date"] <= seg["endDate"] and days_between_iso(seg["startDate"], d["absence_date"]) >= 14 for seg in segments)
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
          "is_taxable": True,
          "is_avgift_basis": False,
          "is_vacation_basis": False,
          "is_gross_deduction": True,
        }
      )

  def vacation_basis_suffix(qualifies: bool) -> str:
    return "" if qualifies else ", ej semestergrundande"

  # VAB: 120 calendar dates per intjänandeår are semestergrundande (SemL 17 §); split by date, deducted by hours.
  if vab_days:
    for rows, qualifies in _split_at_vacation_basis_cap(vab_days, vab_days_ytd):
      equivalent = sum_days(rows)
      vab = calculate_vab_deduction(monthly_salary, equivalent, vab_days_ytd, daily_divisor)
      line_items.append(
        {
          "item_type": "vab",
          "description": f"VAB ({len(rows)} dagar{vacation_basis_suffix(qualifies)})",
          "quantity": _r(equivalent),
          "amount": -vab["deduction"],
          "is_taxable": True,
          "is_avgift_basis": True,
          "is_vacation_basis": qualifies,
          "is_gross_deduction": True,
        }
      )

  # Parental leave: 120 dates per pregnancy (SemL 17 a §). Under the calendar convention the episode is priced as a
  # whole and shared over the parts by weighted days.
  if parental_days:
    parts = _split_at_vacation_basis_cap(parental_days, parental_days_pregnancy_ytd)
    calendar_parental = allocate_across_parts(calendar_deduction_for("parental"), parts) if calendar_long_leave else None
    for idx, (rows, qualifies) in enumerate(parts):
      equivalent = sum_days(rows)
      parental = calculate_parental_leave_deduction(monthly_salary, equivalent, parental_days_pregnancy_ytd, daily_divisor)
      line_items.append(
        {
          "item_type": "parental_leave",
          "description": f"Föräldraledighet ({len(rows)} dagar{vacation_basis_suffix(qualifies)})",
          "quantity": _r(equivalent),
          "amount": -(calendar_parental[idx] if calendar_parental else parental["deduction"]),
          "is_taxable": True,
          "is_avgift_basis": True,
          "is_vacation_basis": qualifies,
          "is_gross_deduction": True,
        }
      )

  # Unpaid leave (tjänstledighet utan lön): one daily rate per day, not semestergrundande (SemL 17 §).
  # is_gross_deduction stays false: the engine's absence step already subtracts unpaid_leave rows.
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
        "is_taxable": True,
        "is_avgift_basis": True,
        "is_vacation_basis": False,
        "is_gross_deduction": False,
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
  }


def _finite_positive(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value > 0


class AbsenceLoadError(Exception):
  pass


def _days(result: Any) -> list[dict[str, Any]]:
  return [
    {"absence_date": str(r["absence_date"]), "absence_type": r["absence_type"], "hours": to_double(r["hours"]) if r["hours"] is not None else None}
    for r in result.rows
  ]


async def load_and_derive_absence(
  session: AsyncSession,
  *,
  company_id: Any,
  employee_id: str,
  monthly_salary: float,
  payroll_config: dict[str, Any],
  period_start: str,
  period_end: str,
  karens_periods_adjustment: float | None = None,
  daily_divisor: float | None = None,
  hours_per_day: Any = None,
  hours_per_week: Any = None,
  workdays_per_week: Any = None,
  calculation_policy: dict[str, str] | None = None,
) -> dict[str, Any]:
  """Load every DB input of the derivation and derive (the calculate route's entry point). A failed period, context
  or lookback read raises; the VAB and parental YTD counts read as 0 when their query fails, as in the TS."""
  params = {"c": company_id, "e": employee_id}
  base = "SELECT absence_date, absence_type, hours FROM salary_absence_days WHERE company_id = :c AND employee_id = CAST(CAST(:e AS text) AS uuid)"

  period = await attempt(
    session,
    f"{base} AND absence_date >= CAST(CAST(:s AS text) AS date) AND absence_date <= CAST(CAST(:t AS text) AS date) ORDER BY absence_date",
    {**params, "s": period_start, "t": period_end},
  )
  if period.error is not None:
    raise AbsenceLoadError(f"Failed to load absence days: {db_message(period.error)}")
  period_days = _days(period)

  # The surrounding month on each side, only under the calendar convention: it decides whether an episode touching
  # the window edge is longer than five working days.
  context_days: list[dict[str, Any]] = []
  if (calculation_policy or {}).get("long_leave") == "calendar_after_five_workdays":
    context = await attempt(
      session,
      f"{base} AND absence_date >= CAST(CAST(:s AS text) AS date) AND absence_date <= CAST(CAST(:t AS text) AS date) ORDER BY ctid",
      {**params, "s": _add_days(period_start, -31), "t": _add_days(period_end, 31)},
    )
    if context.error is not None:
      raise AbsenceLoadError(f"Failed to load absence context: {db_message(context.error)}")
    context_days = [d for d in _days(context) if d["absence_date"] < period_start or d["absence_date"] > period_end]

  lookback = await attempt(
    session,
    f"{base} AND absence_type = 'sick' AND absence_date >= CAST(CAST(:s AS text) AS date) AND absence_date < CAST(CAST(:t AS text) AS date) ORDER BY ctid",
    {**params, "s": _add_days(period_start, -365), "t": period_start},
  )
  if lookback.error is not None:
    raise AbsenceLoadError(f"Failed to load absence lookback: {db_message(lookback.error)}")
  lookback_sick_days = _days(lookback)

  year_start = f"{period_start[:4]}-01-01"
  ytd_sql = (
    "SELECT count(*) AS n FROM salary_absence_days WHERE company_id = :c AND employee_id = CAST(CAST(:e AS text) AS uuid) "
    + "AND absence_type = :type AND absence_date >= CAST(CAST(:s AS text) AS date) AND absence_date < CAST(CAST(:t AS text) AS date)"
  )
  vab = await attempt(session, ytd_sql, {**params, "type": "vab", "s": year_start, "t": period_start})
  parental = await attempt(session, ytd_sql, {**params, "type": "parental", "s": year_start, "t": period_start})

  return derive_absence_line_items(
    monthly_salary=monthly_salary,
    payroll_config=payroll_config,
    period_days=period_days,
    lookback_sick_dates=[d["absence_date"] for d in lookback_sick_days],
    lookback_sick_days=lookback_sick_days,
    vab_days_ytd=vab.rows[0]["n"] if vab.error is None else 0,
    parental_days_pregnancy_ytd=parental.rows[0]["n"] if parental.error is None else 0,
    karens_periods_adjustment=karens_periods_adjustment,
    daily_divisor=daily_divisor,
    hours_per_day=hours_per_day,
    hours_per_week=hours_per_week,
    workdays_per_week=workdays_per_week,
    calculation_policy=calculation_policy,
    period_start=period_start,
    period_end=period_end,
    context_days=context_days,
  )
