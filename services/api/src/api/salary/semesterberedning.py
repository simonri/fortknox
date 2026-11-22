"""The value of one vacation day (the dayValueSek part of src/lib/salary/semesterberedning.ts, ported early by
salary.api.04 for the employment-degree pins; the semesterlöneskuld year-close stays with salary.api.08).

A simplified BFNAR 2016:10 value of one vacation day in SEK, shared by the year-close, the MCP vacation-balance tool
and the v1 vacation-balance route, so all three agree on the semesterlöneskuld estimate and a kollektivavtal
semesterlön rate (employees.vacation_pay_rate) reaches every one of them. Computed on the TS's doubles.
"""

from typing import Any

from api.money import round_ore_double, to_double
from api.salary.vacation_pay_rate import resolve_vacation_pay_rate
from api.salary.work_schedule import daily_divisor, degree_adjusted_monthly_salary


def day_value_sek(emp: dict[str, Any]) -> float:
  """`emp` carries the DayValueEmployee fields: vacation_rule, vacation_days_per_year, vacation_pay_rate,
  salary_type, monthly_salary, employment_degree, hourly_rate, hours_per_week, workdays_per_week and optionally
  semestertillagg_rate (sammalöneregeln tillägg per day; absent or null = statutory 0.43 %)."""
  rate = resolve_vacation_pay_rate(emp["vacation_days_per_year"], emp.get("vacation_pay_rate"))
  days_per_year = max(to_double(emp["vacation_days_per_year"]), 1)
  if emp["salary_type"] == "hourly":
    hours_per_week = emp.get("hours_per_week")
    annual_basis = to_double(emp.get("hourly_rate") or 0) * (40 if hours_per_week is None else to_double(hours_per_week)) * 52
    return round_ore_double((annual_basis * rate) / days_per_year)
  # monthly_salary is the full-time salary; a part-timer's vacation day is worth a day of the pay they actually earn.
  monthly = degree_adjusted_monthly_salary(emp.get("monthly_salary"), emp.get("employment_degree"))
  if emp["vacation_rule"] == "sammaloneregeln":
    # Dagslön + semestertillägg per day at the employee's configured rate (many CBAs use 0.8 %); the statutory floor
    # 0.43 % when absent.
    tillagg = emp.get("semestertillagg_rate")
    tillagg = 0.0043 if tillagg is None else to_double(tillagg)
    return round_ore_double(monthly / daily_divisor(emp.get("workdays_per_week")) + monthly * tillagg)
  return round_ore_double((monthly * 12 * rate) / days_per_year)
