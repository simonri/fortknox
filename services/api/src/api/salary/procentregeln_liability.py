"""The value of the procentregeln part of the semesterlöneskuld, from the semesterlönegrundande lön the days were earned
on rather than today's salary (port of src/lib/salary/procentregeln-liability.ts, ported early by salary.delta.11).

Semesterlagen 16 b §: semesterlön under procentregeln is twelve per cent (or the agreed rate) of the
semesterlönegrundande lön of the intjänandeår; 22 §: sparade dagar count as earned in the most recent intjänandeår. The
payout prices a day that way (procentregeln_day_value); a liability valued from the current månadslön (day_value_sek's
estimate) overstates it after a raise and understates it after a cut. Example: an earning year of 12 x 40 000, a salary
of 42 000 now and 15 days owed: 2 304 a day, 34 560 kr, where the estimate gives 2 419,20 a day, 36 288 kr.

Counted payslips: booked, or the run being booked (`in_flight_run_id`). The earning year's base follows
procentregeln_day_value's own rule (approved, paid or booked), as the payout does. Computed on the TS's doubles.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso
from api.money import round_ore_double, sum_ore, to_double
from api.salary.vacation_days_pay import ProcentregelnBasisPayslip, ProcentregelnDayValue, load_procentregeln_basis_payslips, procentregeln_day_value
from api.salary.vacation_liability_days import VacationLiabilityDays
from api.salary.vacation_net_days import round_paid_days
from api.salary.vacation_pay_rate import resolve_vacation_pay_rate
from api.salary.vacation_year import get_vacation_year_start
from api.salary.variable_vacation_pay import previous_vacation_year_start


@dataclass(frozen=True, slots=True)
class ProcentregelnLiabilityValue:
  """Two values of one employee as of a date.

  per_day: one paid day of the days owed, priced the way the payout prices a day taken the day after the date. None when
  Fortknox does not hold that whole earning year (a new company, a cutover, a hire during the year): the caller falls
  back to the estimate.

  earning_sek: the semesterlön of the days being earned in the running intjänandeår, the rate times the semesterunderlag
  of the payslips paid in it so far (16 b §; the figure the per-run accrual books). The running intjänandeår is the
  running vacation year on either basis. None when a month the employee was employed has passed without a counted
  payslip."""

  basis: str
  per_day: float | None
  earning_sek: float | None


def _month_index(month: str) -> int:
  return int(month[0:4]) * 12 + int(month[5:7]) - 1


def _month(index: int) -> str:
  return f"{index // 12}-{index % 12 + 1:02d}"


def procentregeln_liability_value(
  *, employee: Mapping[str, Any], basis: str, as_of_date: str, payslips: Sequence[ProcentregelnBasisPayslip], in_flight_run_id: str | None = None
) -> ProcentregelnLiabilityValue:
  """One employee's values from their payslips. `employee` carries vacation_days_per_year, vacation_pay_rate,
  employment_start and employment_end. Pure."""
  days_per_year = to_double(employee["vacation_days_per_year"])
  employment_start, employment_end = employee["employment_start"], employee.get("employment_end")
  rate = resolve_vacation_pay_rate(days_per_year, employee.get("vacation_pay_rate"))
  day = procentregeln_day_value(
    payment_date=add_days_iso(as_of_date, 1),
    basis=basis,
    employment_start=employment_start,
    employment_end=employment_end,
    vacation_days_per_year=days_per_year,
    vacation_pay_rate=employee.get("vacation_pay_rate"),
    payslips=payslips,
  )

  running_start = get_vacation_year_start(as_of_date, basis)
  counted = [p for p in payslips if (p.status == "booked" or p.salary_run_id == in_flight_run_id) and running_start <= p.payment_date <= as_of_date]
  # Every month the employee was employed that has fully passed needs a counted payslip calculated under procentregeln;
  # the running month may still be unpaid.
  first = _month_index(max(employment_start, running_start))
  last = _month_index(as_of_date) - 1
  if employment_end:
    last = min(last, _month_index(employment_end))
  paid_months = {p.payment_date[:7] for p in counted if p.vacation_basis is not None}
  missing = any(_month(n) not in paid_months for n in range(first, last + 1))
  return ProcentregelnLiabilityValue(
    basis=basis,
    per_day=day.per_day if isinstance(day, ProcentregelnDayValue) else None,
    earning_sek=None if missing else round_ore_double(rate * to_double(sum_ore([p.vacation_basis or 0 for p in counted]))),
  )


async def load_procentregeln_liability_values(
  session: AsyncSession, *, company_id: Any, basis: str, as_of_date: str, employees: Sequence[Mapping[str, Any]], in_flight_run_id: str | None = None
) -> dict[str, ProcentregelnLiabilityValue]:
  """The values for the given procentregeln employees as of a date: their payslips from the start of the earning year of
  the day after the date (and of the running year) up to and including the date. A failed read raises."""
  if not employees:
    return {}
  day_after = add_days_iso(as_of_date, 1)
  payslips = await load_procentregeln_basis_payslips(
    session,
    company_id=company_id,
    employee_ids=[e["id"] for e in employees],
    from_=min(previous_vacation_year_start(get_vacation_year_start(day_after, basis)), get_vacation_year_start(as_of_date, basis)),
    to=day_after,
  )
  return {
    e["id"]: procentregeln_liability_value(
      employee=e, basis=basis, as_of_date=as_of_date, payslips=payslips.get(e["id"], []), in_flight_run_id=in_flight_run_id
    )
    for e in employees
  }


@dataclass(frozen=True, slots=True)
class ProcentregelnLiabilitySek:
  """day_value: what one valued day is worth. valued_days: the days priced at day_value; the rest of the liability is
  the running intjänandeår's semesterlön. from_earning_year: no day was priced at the estimate from today's pay."""

  day_value: float
  valued_days: float
  liability: float
  from_earning_year: bool


def procentregeln_liability_sek(days: VacationLiabilityDays, value: ProcentregelnLiabilityValue | None, estimate_day_value: float) -> ProcentregelnLiabilitySek:
  """A procentregeln employee's liability: the days owed at the earning year's day value, plus on the statutory basis the
  running intjänandeår's semesterlön.

  Under sammanfallande semesterår (calendar) the payout prices the running year's days at the previous year's day value,
  so the liability does too; where the payout has none (not employed the whole previous year, or its payslips are
  missing) the running year's own days are worth its semesterlön so far over the days it has earned (16 b §, 7 §). Where
  the running year's pay is missing too, the estimate from today's pay stands in. Pure."""
  per_day = value.per_day if value is not None else None
  earning_sek = value.earning_sek if value is not None else None
  earned_days = days.get("current_year_earned_days", 0)
  if value is not None and value.basis == "calendar" and per_day is None and earning_sek is not None and days["current_year_days"] > 0 and earned_days > 0:
    running_day_value = round_ore_double(earning_sek / earned_days)
    other_days = round_paid_days(days["total_days"] - days["current_year_days"])
    if other_days <= 0:
      return ProcentregelnLiabilitySek(running_day_value, days["total_days"], round_ore_double(days["total_days"] * running_day_value), True)
    # Sparade dagar or an earlier year not closed yet: those days keep the estimate.
    liability = round_ore_double(other_days * estimate_day_value + days["current_year_days"] * running_day_value)
    return ProcentregelnLiabilitySek(estimate_day_value, other_days, liability, False)
  day_value = estimate_day_value if per_day is None else per_day
  owed_days = days["total_days"] - days["earning_days"]
  earning: float = 0
  if days["earning_days"] > 0:
    earning = days["earning_days"] * estimate_day_value if earning_sek is None else earning_sek
  return ProcentregelnLiabilitySek(
    day_value=day_value,
    valued_days=round_ore_double(owed_days),
    liability=round_ore_double(owed_days * day_value + earning),
    from_earning_year=(per_day is not None or owed_days <= 0) and (days["earning_days"] == 0 or earning_sek is not None),
  )
