"""Absence calculation for Swedish payroll: Sjuklönelagen (SjLL), Semesterlagen and Föräldraledighetslagen (port of
src/lib/salary/absence-calculator.ts, ported early by salary.api.01). Computed on the TS's doubles; `_r` is its
inline Math.round(x * 100) / 100 and round_ore_double its roundOre. Config is the camelCase PayrollConfig."""

from typing import Any

from api.common.js_json import js_number
from api.money import js_math_round, round_ore_double, to_double
from api.salary.vacation_pay_rate import resolve_vacation_pay_rate


def _r(x: float) -> float:
  return js_math_round(x * 100) / 100


def _step(label: str, formula: str, input_: dict[str, Any], output: float) -> dict[str, Any]:
  return {"label": label, "formula": formula, "input": input_, "output": output}


def calculate_sjuklon(
  monthly_salary: float, sick_days: float, config: dict[str, Any], is_aterinsjuknande: bool = False, daily_divisor: float = 21
) -> dict[str, Any]:
  """Sjuklön for a sick period: day 1 karensavdrag (20 % of monthly × 12/52 × 80 %), days 2-14 at 80 % of the daily
  rate, day 15+ Försäkringskassan. Återinsjuknande within 5 calendar days continues the period (no new karens)."""
  sjuklon_rate = to_double(config["sjuklonRate"])
  karens_factor = to_double(config["karensavdragFactor"])
  steps: list[dict[str, Any]] = []

  daily_rate = _r(monthly_salary / daily_divisor)
  steps.append(_step("Dagslön", f"monthly_salary / {js_number(daily_divisor)}", {"monthly_salary": monthly_salary}, daily_rate))

  weekly_rate = _r(monthly_salary * 12 / 52 * sjuklon_rate)
  steps.append(_step("Veckosjuklön", "monthly × 12/52 × 80%", {"monthly_salary": monthly_salary, "sjuklon_rate": sjuklon_rate}, weekly_rate))

  karensavdrag = 0.0
  if not is_aterinsjuknande:
    karensavdrag = _r(weekly_rate * karens_factor)
    steps.append(_step("Karensavdrag", "veckosjuklön × 20%", {"weekly_sjuklon": weekly_rate, "factor": karens_factor}, karensavdrag))
  else:
    steps.append(_step("Karensavdrag (återinsjuknande)", "0 (inom 5 kalenderdagar)", {}, 0))

  sjuklon_days = min(max(sick_days - (0 if is_aterinsjuknande else 1), 0), 13)
  sjuklon_amount = _r(daily_rate * sjuklon_rate * sjuklon_days)
  steps.append(
    _step("Sjuklön dag 2-14", "dagslön × 80% × sjukdagar", {"daily_rate": daily_rate, "sjuklon_rate": sjuklon_rate, "days": sjuklon_days}, sjuklon_amount)
  )

  normal_pay = _r(daily_rate * sick_days)
  total_deduction = _r(normal_pay - sjuklon_amount + karensavdrag)
  steps.append(
    _step(
      "Löneavdrag sjukfrånvaro",
      "normal_pay - sjuklön + karensavdrag",
      {"normal_pay": normal_pay, "sjuklon": sjuklon_amount, "karensavdrag": karensavdrag},
      total_deduction,
    )
  )
  return {
    "karensavdrag": karensavdrag,
    "sjuklonDays": sjuklon_days,
    "sjuklonAmount": sjuklon_amount,
    "dailyRate": daily_rate,
    "weeklyRate": weekly_rate,
    "totalDeduction": total_deduction,
    "steps": steps,
  }


def calculate_vab_deduction(monthly_salary: float, vab_days: float, total_vab_days_this_year: float = 0, daily_divisor: float | None = 21) -> dict[str, Any]:
  """VAB (vård av barn): a full daily rate per day (Försäkringskassan compensates the parent); semesterlönegrundande
  for the first 120 days (SemL 17 b §)."""
  divisor = 21 if daily_divisor is None else daily_divisor
  daily_rate = _r(monthly_salary / divisor)
  deduction = _r(daily_rate * vab_days)
  return {
    "deduction": deduction,
    "semesterGrundande": total_vab_days_this_year + vab_days <= 120,
    "steps": [_step("VAB-avdrag", "dagslön × vab_dagar", {"daily_rate": daily_rate, "vab_days": vab_days, "ytd_days": total_vab_days_this_year}, deduction)],
  }


def calculate_parental_leave_deduction(
  monthly_salary: float, parental_days: float, total_parental_days_this_pregnancy: float = 0, daily_divisor: float | None = 21
) -> dict[str, Any]:
  """Parental leave: a full daily rate per day; semesterlönegrundande for the first 120 days per pregnancy (SemL 17 a §)."""
  divisor = 21 if daily_divisor is None else daily_divisor
  daily_rate = _r(monthly_salary / divisor)
  deduction = _r(daily_rate * parental_days)
  return {
    "deduction": deduction,
    "semesterGrundande": total_parental_days_this_pregnancy + parental_days <= 120,
    "steps": [_step("Föräldraledigavdrag", "dagslön × föräldradagar", {"daily_rate": daily_rate, "parental_days": parental_days}, deduction)],
  }


def calculate_vacation_pay(
  *,
  monthly_salary: float,
  vacation_days_taken: float,
  vacation_rule: str,
  semestertillagg_rate: float,
  vacation_days_per_year: float,
  vacation_pay_rate: float | None = None,
) -> dict[str, Any]:
  """Vacation pay for taken days: sammalöneregeln (SemL 16 a §) pays the regular salary plus semestertillägg per day;
  procentregeln (16 §) 12 % of the basis (14.4 % at 30 days) or the kollektivavtal rate."""
  if vacation_rule == "none":
    return {
      "amount": 0,
      "tillagg": 0,
      "steps": [_step("Semesterlön (avstängd)", "ingen separat semesterlön: ingår i månadslönen", {"days": vacation_days_taken}, 0)],
    }
  if vacation_rule == "sammaloneregeln":
    tillagg = _r(monthly_salary * semestertillagg_rate * vacation_days_taken)
    return {
      "amount": tillagg,
      "tillagg": tillagg,
      "steps": [
        _step(
          "Semestertillägg (sammalöneregeln)",
          "monthly × tillagg_rate × vacation_days",
          {"monthly_salary": monthly_salary, "rate": semestertillagg_rate, "days": vacation_days_taken},
          tillagg,
        )
      ],
    }
  rate = resolve_vacation_pay_rate(vacation_days_per_year, vacation_pay_rate)
  annual_basis = _r(monthly_salary * 12)
  total_vacation_pay = _r(annual_basis * rate)
  per_day = _r(total_vacation_pay / vacation_days_per_year)
  amount = _r(per_day * vacation_days_taken)
  return {
    "amount": amount,
    "tillagg": 0,
    "steps": [
      _step(
        f"Semesterlön (procentregeln {js_number(round_ore_double(rate * 100))}%)",
        "(annual_basis × rate / entitled_days) × taken_days",
        {"annual_basis": annual_basis, "rate": rate, "entitled_days": vacation_days_per_year, "taken_days": vacation_days_taken},
        amount,
      )
    ],
  }
