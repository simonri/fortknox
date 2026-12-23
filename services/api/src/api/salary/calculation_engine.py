"""The per-employee salary calculation (port of src/lib/salary/calculation-engine.ts, ported early by salary.api.01).

Follows the legally mandated processing order: base salary, additions, absence, bruttolöneavdrag (before tax),
förmånsvärden (reduced by what the employee paid for the benefit), skatteavdrag, net salary, arbetsgivaravgifter,
vacation accrual and the avgifter on it. Computed on the TS's doubles: the input is SalaryCalculationInput with its
camelCase keys, the config the camelCase PayrollConfig, the rates api.salary.tax_tables' TaxTableRate dicts; `_r`
is the TS's Math.round(x * 100) / 100. The step texts are user-visible (the payslip breakdown) and print numbers as
JS does.
"""

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from api.common.format import intl_decimal
from api.common.js_json import js_number
from api.money import js_math_round, round_ore_double, to_double
from api.salary.account_mapping import TAX_FREE_REIMBURSEMENT_TYPES
from api.salary.avgift_tier import avgift_age_tier
from api.salary.benefit_payments import BenefitLine, is_benefit_item_type, resolve_taxable_benefits
from api.salary.extra_tax import StatutoryTaxBranch, compute_extra_tax
from api.salary.js_format import js_to_fixed
from api.salary.line_item_roles import is_base_salary_display_line, line_types_with_role
from api.salary.one_off_tax import group_one_off_bases_by_rate, one_off_tax_for_group, validate_one_off_tax_line
from api.salary.personnummer import calculate_age_at_year_start, decrypt_personnummer
from api.salary.tax_tables import calculate_jamkning_tax, calculate_sidoinkomst_tax, lookup_tax_amount
from api.salary.vacation_pay_rate import resolve_vacation_pay_rate
from api.salary.variable_vacation_pay import sammalone_variable_pay, settled_with_salary, variable_vacation_paid_with_salary
from api.salary.vaxa_stod import VAXA_STOD_CONFIGURED_CAP_FROM, VAXA_STOD_REFUND_STEP_LABEL, is_vaxa_stod_refund_month
from api.salary.work_schedule import degree_adjusted_monthly_salary

# Row types the absence step consumes as signed absence; the gross-deduction step must never see them again.
ABSENCE_ITEM_TYPES = frozenset(line_types_with_role("absence"))

# Summed into gross pay as additions when taxable and not a deduction: the wage additions, traktamente and milersättning
# above the schablon (taxed as salary), and the Grundlön/Timlön type that is not the payslip's own.
ADDITION_ITEM_TYPES: tuple[str, ...] = tuple(line_types_with_role("addition", "base_salary"))


def _r(x: float) -> float:
  return js_math_round(x * 100) / 100


def _n(value: Any) -> str:
  """A number in a template literal (String(x))."""
  return js_number(value) if isinstance(value, int | float) and not isinstance(value, bool) else str(value)


def _f(value: Any) -> float:
  """The double a numeric input held (a stored row's number, or a Decimal from a parsed body)."""
  return to_double(value) if value is not None else 0.0


def _vacation_basis_additions(line_items: list[dict[str, Any]]) -> float:
  """Vacation-basis rows that ADD to the base salary: not semesterersättning (semesterlön is not semesterlönegrundande,
  SemL 16 §). The payslip's own Grundlön/Timlön row was dropped before any step."""
  total = 0.0
  for li in line_items:
    if li["isVacationBasis"] and li["itemType"] != "semesterersattning":
      total += li["amount"]
  return total


def _absence_vacation_basis_step(input_: dict[str, Any]) -> dict[str, Any] | None:
  """Hourly pay's semesterlönegrundande frånvaro (SemL 16 b § tredje stycket): the base gets the income the employee
  would have had working, timlön × the hours. None when there is nothing to add; never for monthly pay, whose salary
  already is that income."""
  if input_["salaryType"] != "hourly":
    return None
  hours = input_.get("qualifyingAbsenceHours") or 0
  rate = input_.get("hourlyRate") or 0
  amount = round_ore_double(rate * hours)
  if not amount > 0:
    return None
  return _step(
    "Semesterlönegrundande frånvaro (Semesterlagen 16 b §)",
    "timlön × timmar den anställde skulle ha arbetat (sjukdom, VAB och föräldraledighet inom taket)",
    {"hourly_rate": rate, "hours": hours},
    amount,
  )


_TRAILING_ZEROS = re.compile(r"\.?0+$")


def fmt_pct(decimal: float, decimals: int = 2) -> str:
  """A rate (0.2081) as a Swedish percentage ("20,81 %"), trailing zeros stripped."""
  pct = decimal * 100
  rounded = js_math_round(pct * 10**decimals) / 10**decimals
  text = _TRAILING_ZEROS.sub("", js_to_fixed(rounded, decimals), count=1).replace(".", ",", 1)
  return f"{text} %"


def fmt_kr(amount: float) -> str:
  """A whole-krona amount with sv-SE grouping and the "kr" suffix ("25 000 kr")."""
  return f"{intl_decimal(js_math_round(amount))} kr"


# ── Partial-month proration ──────────────────────────────────────────────────────────────────────────────────────

_DAY = timedelta(days=1)


def _date(s: str) -> datetime:
  return datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=UTC)


def _count_workdays_inclusive(start: str, end: str) -> int:
  """Mon-Fri days between start and end inclusive (0 when start > end); bank holidays are NOT excluded, matching
  the 21-workday daily-rate convention."""
  if start > end:
    return 0
  d = _date(start)
  stop = _date(end)
  workdays = 0
  while d <= stop:
    if d.weekday() < 5:
      workdays += 1
    d += _DAY
  return workdays


def prorate_base_salary_for_period(employment_start: str | None, employment_end: str | None, period_start: str | None, period_end: str | None) -> float:
  """The share of the pay period employed, in Mon-Fri workdays: 1 for a full period (or missing dates), 0 when not
  employed in it at all."""
  if not period_start or not period_end:
    return 1
  if not employment_start:
    return 1
  effective_start = max(employment_start, period_start)
  effective_end = min(employment_end, period_end) if employment_end else period_end
  if effective_start > effective_end:
    return 0
  if employment_start <= period_start and (not employment_end or employment_end >= period_end):
    return 1
  overlap = _count_workdays_inclusive(effective_start, effective_end)
  total = _count_workdays_inclusive(period_start, period_end)
  if total == 0:
    return 1
  ratio = overlap / total
  if ratio < 0:
    return 0
  if ratio > 1:
    return 1
  return ratio


def _prorate_monthly_base(input_: dict[str, Any]) -> dict[str, Any]:
  """The degree-adjusted monthly base for the period, prorated for an employment starting or ending inside it under
  the partial_month convention: workdays (the historical ratio) or annual_calendar_days (round(base × 12 / 365) ×
  calendar days employed, 365 also in a leap year; a full month pays the full base)."""
  full = degree_adjusted_monthly_salary(input_.get("monthlySalary"), input_.get("employmentDegree"))
  period_start = input_.get("periodStart")
  period_end = input_.get("periodEnd")
  employment_start = input_.get("employmentStart")
  employment_end = input_.get("employmentEnd")
  policy = input_.get("calculationPolicy") or {}
  if policy.get("partial_month") != "annual_calendar_days":
    ratio = prorate_base_salary_for_period(employment_start, employment_end, period_start, period_end)
    prorated = ratio < 1 and bool(period_start) and bool(period_end)
    return {"baseSalary": _r(full * ratio) if prorated else full, "prorated": prorated, "ratio": ratio}
  if not period_start or not period_end or not employment_start:
    return {"baseSalary": full, "prorated": False, "ratio": 1}
  start = max(employment_start, period_start)
  end = min(employment_end, period_end) if employment_end else period_end
  if start > end:
    return {"baseSalary": 0, "prorated": True, "ratio": 0, "calendarDays": 0}
  if start == period_start and end == period_end:
    return {"baseSalary": full, "prorated": False, "ratio": 1}
  days = (_date(end) - _date(start)).days + 1
  period_days = (_date(period_end) - _date(period_start)).days + 1
  return {"baseSalary": _r(_r((full * 12) / 365) * days), "prorated": True, "ratio": days / period_days, "calendarDays": days}


def monthly_base_salary(input_: dict[str, Any]) -> float:
  """The base-salary amount of a monthly employee in a period: the calculation's Step 1, shared with the refresh of
  the displayed 'Grundlön' row so the two never disagree on a partial month."""
  return _prorate_monthly_base(input_)["baseSalary"]


# ── Main calculation ─────────────────────────────────────────────────────────────────────────────────────────────


def _step(label: str, formula: str, input_: dict[str, Any], output: float | None) -> dict[str, Any]:
  return {"label": label, "formula": formula, "input": input_, "output": output}


def calculate_salary(input_: dict[str, Any], config: dict[str, Any], tax_rates: list[dict[str, Any]]) -> dict[str, Any]:
  """One employee's salary in a run (SalaryCalculationResult)."""
  steps: list[dict[str, Any]] = []
  # The payslip's own Grundlön or Timlön row shows Step 1 and is never an input; one of the other type is pay on top
  # (extra hours at timlön on a monthly payslip), a Step 2 addition.
  line_items: list[dict[str, Any]] = [li for li in input_["lineItems"] if not is_base_salary_display_line(li["itemType"], [input_["salaryType"]])]
  policy = input_.get("calculationPolicy") or {}
  period_start = input_.get("periodStart")
  period_end = input_.get("periodEnd")
  employment_start = input_.get("employmentStart")
  employment_end = input_.get("employmentEnd")

  # Step 1: base salary.
  if input_["salaryType"] == "monthly":
    degree_adjusted = degree_adjusted_monthly_salary(input_["monthlySalary"], input_["employmentDegree"])
    proration = _prorate_monthly_base(input_)
    if proration["prorated"] and period_start and period_end:
      base_salary = proration["baseSalary"]
      overlap_start = employment_start if employment_start and employment_start > period_start else period_start
      overlap_end = employment_end if employment_end and employment_end < period_end else period_end
      calendar_days = policy.get("partial_month") == "annual_calendar_days"
      step_input: dict[str, Any] = {
        "monthly_salary": input_["monthlySalary"],
        "employment_degree": input_["employmentDegree"],
        "degree_adjusted": degree_adjusted,
        "overlap_start": overlap_start,
        "overlap_end": overlap_end,
        "proration_ratio": js_math_round(proration["ratio"] * 10000) / 10000,
      }
      if calendar_days:
        step_input["calendar_days"] = proration.get("calendarDays") or 0
      steps.append(
        _step(
          "Grundlön (proportionerad anställningsperiod)",
          "avrundad (månadslön × sysselsättningsgrad / 100 × 12 / 365) × kalenderdagar i anställning"
          if calendar_days
          else "månadslön × (sysselsättningsgrad / 100) × (arbetsdagar i anställning / arbetsdagar i period)",
          step_input,
          base_salary,
        )
      )
    else:
      base_salary = degree_adjusted
      steps.append(
        _step(
          "Grundlön",
          "månadslön × (sysselsättningsgrad / 100)",
          {"monthly_salary": input_["monthlySalary"], "employment_degree": input_["employmentDegree"]},
          base_salary,
        )
      )
  else:
    hours = input_.get("hoursWorked") or 0
    rate = input_.get("hourlyRate") or 0
    base_salary = _r(rate * hours)
    steps.append(_step("Grundlön (timavlönad)", "timlön × arbetade timmar", {"hourly_rate": rate, "hours_worked": hours}, base_salary))

  # Step 2: additions (OB and tiered overtime were priced by the shift-premium engine; signed taxable cash rows).
  additions = [li for li in line_items if li["itemType"] in ADDITION_ITEM_TYPES and li["isTaxable"] and not li["isGrossDeduction"] and not li["isNetDeduction"]]
  total_additions = _r(_sum(li["amount"] for li in additions))
  if total_additions != 0:
    steps.append(_step("Tillägg (övertid, OB, bonus, provision)", "summa tillägg", {"count": len(additions)}, total_additions))

  # Step 3: absence (signed).
  absence_items = [li for li in line_items if li["itemType"] in ABSENCE_ITEM_TYPES]
  total_absence = _r(_sum(li["amount"] for li in absence_items))
  if total_absence != 0:
    steps.append(_step("Frånvaro (sjuk, VAB, semester, föräldraledig)", "summa frånvaroposter", {"count": len(absence_items)}, total_absence))

  # Step 4: bruttolöneavdrag, before tax. The derived absence rows also carry is_gross_deduction (for the booking)
  # and were consumed in Step 3, so they are excluded here. Signed, as the booking reads the rows.
  gross_deduction_items = [li for li in line_items if li["isGrossDeduction"] and li["itemType"] not in ABSENCE_ITEM_TYPES]
  total_gross_deductions = _r(0 - _sum(li["amount"] for li in gross_deduction_items))
  if total_gross_deductions != 0:
    steps.append(_step("Bruttolöneavdrag", "summa bruttoavdrag", {"count": len(gross_deduction_items)}, -total_gross_deductions))

  # Step 4b: semesterersättning paid out on every salary instead of accrued.
  absence_basis_step = _absence_vacation_basis_step(input_)
  absence_basis = absence_basis_step["output"] if absence_basis_step else 0
  vacation_compensation = 0.0
  if input_["vacationRule"] == "semesterersattning":
    rate = resolve_vacation_pay_rate(input_["vacationDaysPerYear"], input_.get("vacationPayRate"))
    if absence_basis_step:
      steps.append(absence_basis_step)
    compensation_basis = _r(base_salary + _vacation_basis_additions(line_items) + absence_basis)
    vacation_compensation = _r(compensation_basis * rate)
    steps.append(
      _step(
        f"Semesterersättning ({fmt_pct(rate)})",
        f"semesterunderlag × {fmt_pct(rate)} (betalas ut, ingen avsättning)",
        {"compensation_basis": compensation_basis, "rate": rate},
        vacation_compensation,
      )
    )

  gross_salary = _r(base_salary + total_additions + total_absence + vacation_compensation - total_gross_deductions)
  steps.append(
    _step(
      "Bruttolön",
      "grundlön + tillägg + frånvaro + semesterersättning − bruttoavdrag" if vacation_compensation > 0 else "grundlön + tillägg + frånvaro − bruttoavdrag",
      {
        "base": base_salary,
        "additions": total_additions,
        "absence": total_absence,
        "vacation_compensation": vacation_compensation,
        "gross_deductions": total_gross_deductions,
      },
      gross_salary,
    )
  )

  # Step 5: förmånsvärden, after what the employee paid for the benefit via nettolöneavdrag (never below zero).
  resolution = resolve_taxable_benefits([BenefitLine(item_type=li["itemType"], amount=li["amount"], benefit_type=li.get("benefitType")) for li in line_items])
  if not resolution.ok or resolution.benefits is None:
    raise ValueError(resolution.error)
  benefits = resolution.benefits
  benefit_items = [li for li in line_items if is_benefit_item_type(li["itemType"])]
  total_benefits = benefits.taxable_total
  if benefits.gross_total > 0:
    steps.append(_step("Förmånsvärden", "summa förmåner", {"count": len(benefit_items)}, benefits.gross_total))
  if benefits.reduction > 0:
    steps.append(
      _step(
        "Förmånsvärde efter den anställdes betalning",
        "förmånsvärde − betalning via nettolöneavdrag (lägst 0)",
        {"benefit_values": benefits.gross_total, "employee_payment": benefits.paid, "reduction": benefits.reduction},
        total_benefits,
      )
    )

  taxable_income = _r(gross_salary + total_benefits)
  steps.append(_step("Skattegrundande inkomst", "bruttolön + förmåner", {"gross_salary": gross_salary, "benefit_values": total_benefits}, taxable_income))

  # Step 6: skatteavdrag. Engångsskatt lines leave the monthly table and are taxed per rate group; jämkning, the flat
  # 30 % paths and F-skatt govern the whole payslip.
  for li in line_items:
    one_off_error = validate_one_off_tax_line(
      {
        "one_off_tax_percent": li.get("oneOffTaxPercent"),
        "item_type": li["itemType"],
        "amount": li["amount"],
        "is_taxable": li["isTaxable"],
        "is_gross_deduction": li["isGrossDeduction"],
        "is_net_deduction": li["isNetDeduction"],
      }
    )
    if one_off_error:
      raise ValueError(one_off_error)
  one_off_by_rate = {rate: to_double(basis) for rate, basis in group_one_off_bases_by_rate(line_items).items()}
  one_off_basis = _r(_sum(one_off_by_rate.values()))
  # Untouched when no line carries a percentage, so the table path is the historical one (a negative income too).
  regular_taxable_income = max(0, _r(taxable_income - one_off_basis)) if one_off_by_rate else taxable_income

  payment_date: str = input_["paymentDate"]
  payment_year = int(payment_date.split("-")[0])
  f_skatt = input_["fSkattStatus"]
  jamkning = input_.get("jamkningPercentage")

  if f_skatt == "f_skatt":
    tax_branch: StatutoryTaxBranch = "f_skatt"
    tax_withheld: float = 0
    steps.append(_step("Skatteavdrag (F-skatt)", "F-skattsedel: inget skatteavdrag görs", {}, 0))
  elif f_skatt == "not_verified":
    tax_branch = "not_verified"
    tax_withheld = calculate_sidoinkomst_tax(taxable_income)
    steps.append(_step("Skatteavdrag (ej verifierad)", "skattegrundande inkomst × 30 %", {"taxable_income": taxable_income}, tax_withheld))
  elif input_["isSidoinkomst"]:
    tax_branch = "sidoinkomst"
    tax_withheld = calculate_sidoinkomst_tax(taxable_income)
    steps.append(_step("Skatteavdrag (sidoinkomst 30 %)", "skattegrundande inkomst × 30 %", {"taxable_income": taxable_income}, tax_withheld))
  elif jamkning is not None and _is_jamkning_valid(input_.get("jamkningValidFrom"), input_.get("jamkningValidTo"), payment_date):
    tax_branch = "jamkning"
    tax_withheld = calculate_jamkning_tax(taxable_income, jamkning)
    steps.append(
      _step(
        f"Skatteavdrag (jämkning {_n(jamkning)} %)",
        f"skattegrundande inkomst × {_n(jamkning)} %",
        {"taxable_income": taxable_income, "jamkning_percentage": jamkning},
        tax_withheld,
      )
    )
  elif input_.get("taxTableNumber"):
    tax_branch = "table"
    table = input_["taxTableNumber"]
    column = input_["taxColumn"]
    tax_withheld = lookup_tax_amount(table, column, regular_taxable_income, tax_rates)
    steps.append(
      _step(
        f"Skatteavdrag (tabell {_n(table)}, kolumn {_n(column)})",
        f"skattetabell {_n(table)}, kolumn {_n(column)}, inkomst {fmt_kr(regular_taxable_income)}",
        {"table": table, "column": column, "taxable_income": regular_taxable_income},
        tax_withheld,
      )
    )
    rounding = policy.get("one_off_tax_rounding") or "truncate"
    for rate, basis in sorted(one_off_by_rate.items(), key=lambda kv: to_double(kv[0])):
      tax = one_off_tax_for_group(basis, rate, rounding)
      tax_withheld += tax
      steps.append(
        _step(
          f"Engångsskatt ({_n(rate)} %)",
          f"engångsbelopp × {_n(rate)} %, avrundat till hel krona" if rounding == "nearest" else f"engångsbelopp × {_n(rate)} %, öretal bortfaller",
          {"basis": basis, "percent": rate},
          tax,
        )
      )
  else:
    tax_branch = "fallback"
    tax_withheld = calculate_sidoinkomst_tax(taxable_income)
    steps.append(_step("Skatteavdrag (30 % schablon)", "skattegrundande inkomst × 30 %", {"taxable_income": taxable_income}, tax_withheld))

  # Signed, as the booking and the förmån resolver read the rows: a positive row repays the employee.
  net_deduction_items = [li for li in line_items if li["isNetDeduction"]]
  total_net_deductions = _r(0 - _sum(li["amount"] for li in net_deduction_items))

  # Step 6b: förhöjt skatteavdrag (SFL 11 kap. 22 §), on top of the statutory tax.
  extra_tax = compute_extra_tax(
    amount=input_.get("extraTaxAmount"),
    percentage=input_.get("extraTaxPercentage"),
    branch=tax_branch,
    taxable_income=taxable_income,
    gross_salary=gross_salary,
    net_deductions=total_net_deductions,
    statutory_tax=tax_withheld,
  )
  if extra_tax.step:
    steps.append(extra_tax.step)
  tax_withheld += extra_tax.extra

  # Step 7: net salary.
  net_salary = _r(gross_salary - tax_withheld - total_net_deductions)
  steps.append(
    _step("Nettolön", "bruttolön − skatt − nettoavdrag", {"gross": gross_salary, "tax": tax_withheld, "net_deductions": total_net_deductions}, net_salary)
  )

  # Step 7a: kostnadsersättning (skattefri): rides on the payout only, after tax and net deductions.
  reimbursement_items = [li for li in line_items if li["itemType"] in TAX_FREE_REIMBURSEMENT_TYPES]
  tax_free_reimbursements = _r(_sum(li["amount"] for li in reimbursement_items))
  if tax_free_reimbursements != 0:
    net_salary = _r(net_salary + tax_free_reimbursements)
    steps.append(
      _step(
        "Kostnadsersättning (skattefri)",
        "nettolön + skattefria ersättningar (utlägg, traktamente, milersättning)",
        {"count": len(reimbursement_items), "reimbursements": tax_free_reimbursements},
        net_salary,
      )
    )

  # Step 7b: öresavrundning to a whole krona (positive payouts only), in integer öre; 'up' or 'nearest'.
  net_rounding: float = 0
  if input_.get("roundNetToWholeKrona") and net_salary > 0:
    net_ore = js_math_round(net_salary * 100)
    remainder_ore = math.fmod(net_ore, 100)
    if remainder_ore != 0:
      nearest = policy.get("net_rounding") == "nearest"
      rounded_ore = js_math_round(net_ore / 100) * 100 if nearest else net_ore + 100 - remainder_ore
      net_rounding = (rounded_ore - net_ore) / 100
      net_salary = rounded_ore / 100
      steps.append(
        _step(
          "Öresavrundning (närmaste hela krona)" if nearest else "Öresavrundning (uppåt till hel krona)",
          "nettolön avrundas till närmaste hela krona" if nearest else "nettolön avrundas uppåt till hel krona",
          {"net_before_rounding": _r(net_ore / 100), "rounding": net_rounding},
          net_salary,
        )
      )

  # Step 8: arbetsgivaravgifter.
  avgifter = calculate_avgifter_rate(input_, config, payment_year)
  avgifter_basis: float = 0 if f_skatt == "f_skatt" else _r(gross_salary + total_benefits)
  youth_cap = config.get("avgifterYouthSalaryCap")
  avgifter_total = _f(config["avgifterTotal"])
  if avgifter["category"] == "youth" and youth_cap and avgifter_basis > youth_cap:
    reduced_part = _r(youth_cap * avgifter["rate"])
    standard_part = _r((avgifter_basis - youth_cap) * avgifter_total)
    avgifter_amount = _r(reduced_part + standard_part)
    steps.extend(avgifter["steps"])
    steps.append(
      _step(
        "Arbetsgivaravgifter (ungdomsrabatt med tak)",
        f"{fmt_kr(youth_cap)} × {fmt_pct(avgifter['rate'])} + {fmt_kr(avgifter_basis - youth_cap)} × {fmt_pct(avgifter_total)}",
        {"cap": youth_cap, "reduced": reduced_part, "standard": standard_part},
        avgifter_amount,
      )
    )
  else:
    avgifter_amount = _r(avgifter_basis * avgifter["rate"])
    steps.extend(avgifter["steps"])
    steps.append(
      _step(
        "Arbetsgivaravgifter",
        f"avgiftsunderlag × {fmt_pct(avgifter['rate'])}",
        {"avgifter_basis": avgifter_basis, "rate": avgifter["rate"]},
        avgifter_amount,
      )
    )

  # Step 8b: växa-stöd refund (information only).
  vaxa = _vaxa_stod_refund_notice(input_, config, avgifter["category"], avgifter_basis)
  if vaxa:
    steps.append(vaxa["step"])

  # Step 9: vacation accrual on the base plus the additional vacation-basis rows.
  vacation_basis = _r(base_salary + _vacation_basis_additions(line_items) + absence_basis)
  rule = input_["vacationRule"]
  if rule == "none":
    vacation_accrual: float = 0
    steps.append(_step("Semesteravsättning (avstängd)", "ingen semesteravsättning bokas: semester ingår i månadslönen", {}, 0))
  elif rule == "semesterersattning":
    vacation_accrual = 0
    steps.append(
      _step(
        "Semesteravsättning (semesterersättning betald direkt)",
        f"ingen avsättning: {fmt_pct(resolve_vacation_pay_rate(input_['vacationDaysPerYear'], input_.get('vacationPayRate')))} betalas ut på varje lön",
        {},
        0,
      )
    )
  elif rule == "procentregeln":
    rate = resolve_vacation_pay_rate(input_["vacationDaysPerYear"], input_.get("vacationPayRate"))
    if absence_basis_step:
      steps.append(absence_basis_step)
    vacation_accrual = _r(vacation_basis * rate)
    steps.append(
      _step(
        f"Semesteravsättning (procentregeln {fmt_pct(rate)})",
        f"semesterunderlag × {fmt_pct(rate)}",
        {"vacation_basis": vacation_basis, "rate": rate},
        vacation_accrual,
      )
    )
  else:
    # Sammalöneregeln (SemL 16 a §): the month's earned share of the semestertillägg, a share of the MONTHLY salary
    # (degree-adjusted base) per vacation day; independent of the workday schedule. Plus the semesterlön of the variable pay.
    days_earned = input_["vacationDaysPerYear"] / 12
    tillagg_rate = input_["semestertillaggRate"]
    tillagg = _r(base_salary * tillagg_rate * days_earned)
    vacation_accrual = tillagg
    steps.append(
      _step(
        f"Semesteravsättning (sammalöneregeln, tillägg {fmt_pct(tillagg_rate)})",
        f"månadslön × {fmt_pct(tillagg_rate)} × semesterdagar / 12",
        {
          "monthly_base": base_salary,
          "semestertillagg_rate": tillagg_rate,
          "vacation_days_per_year": input_["vacationDaysPerYear"],
          "days_earned_this_month": _r(days_earned),
        },
        vacation_accrual,
      )
    )
    # Rörliga lönedelar (SemL 16 a § tredje stycket): OB, övertid, bonus and provision earn their own semesterlön, paid
    # after the semesterår ends, so it accrues here. What this payslip already pays of it under a kollektivavtal is no
    # liability and lowers it, at most to nothing.
    variable_pay = sammalone_variable_pay(line_items)
    if variable_pay != 0:
      variable_rate = resolve_vacation_pay_rate(input_["vacationDaysPerYear"], input_.get("vacationPayRate"))
      earned = round_ore_double(variable_pay * variable_rate)
      settled = settled_with_salary(variable_vacation_paid_with_salary(line_items), variable_pay, variable_rate)
      variable_part = round_ore_double(earned - settled)
      vacation_accrual = round_ore_double(tillagg + variable_part)
      formula = f"rörlig lön (OB, övertid, bonus, provision) × {fmt_pct(variable_rate)}"
      variable_input = {"variable_pay": variable_pay, "rate": variable_rate}
      if settled > 0:
        formula += " − utbetalt med lönen enligt kollektivavtal"
        variable_input["paid_with_salary"] = settled
      steps.append(_step(f"Semesteravsättning rörliga lönedelar (sammalöneregeln {fmt_pct(variable_rate)})", formula, variable_input, variable_part))

  # Step 10: avgifter on the vacation accrual.
  vacation_accrual_avgifter = _r(vacation_accrual * avgifter["rate"])
  steps.append(
    _step(
      "Arbetsgivaravgifter på semesteravsättning",
      f"semesteravsättning × {fmt_pct(avgifter['rate'])}",
      {"vacation_accrual": vacation_accrual, "avgifter_rate": avgifter["rate"]},
      vacation_accrual_avgifter,
    )
  )

  # Excludes netRounding: every summary recomputes this figure from the stored columns.
  total_employer_cost = _r(gross_salary + avgifter_amount + vacation_accrual + vacation_accrual_avgifter)
  steps.append(
    _step(
      "Total arbetsgivarkostnad",
      "bruttolön + avgifter + semesteravsättning + avgifter på semester",
      {"gross": gross_salary, "avgifter": avgifter_amount, "vacation_accrual": vacation_accrual, "vacation_avgifter": vacation_accrual_avgifter},
      total_employer_cost,
    )
  )

  return {
    "grossSalary": gross_salary,
    "grossDeductions": total_gross_deductions,
    "benefitValues": total_benefits,
    "taxableIncome": taxable_income,
    # The extra included: what 2710 and AGI field 001 carry.
    "taxWithheld": tax_withheld,
    "extraTaxWithheld": extra_tax.extra,
    "netDeductions": total_net_deductions,
    "taxFreeReimbursements": tax_free_reimbursements,
    "netSalary": net_salary,
    "netRounding": net_rounding,
    "avgifterRate": avgifter["rate"],
    "avgifterAmount": avgifter_amount,
    "avgifterBasis": avgifter_basis,
    "avgifterCategory": avgifter["category"],
    "vacationAccrual": vacation_accrual,
    "vacationAccrualAvgifter": vacation_accrual_avgifter,
    "vacationCompensation": vacation_compensation,
    "totalEmployerCost": total_employer_cost,
    "vaxaStodRefund": vaxa["refund"] if vaxa else None,
    # The age that decides the avgift rate is unknown: the avgifter are the standard rate's placeholder, which the
    # caller must not record as a calculation.
    "personnummerUnreadable": avgifter.get("personnummerUnreadable") is True,
    "steps": steps,
  }


def _sum(values: Any) -> float:
  """`reduce((sum, x) => sum + x, 0)` in order."""
  total = 0.0
  for v in values:
    total += v
  return total


def _vaxa_stod_refund_notice(input_: dict[str, Any], config: dict[str, Any], category: str, avgifter_basis: float) -> dict[str, Any] | None:
  """Växa-stöd no longer lowers the avgifter (Lag 2025:1334): this notes the expected refund, the avgifter except
  ålderspensionsavgiften on the underlag up to the monthly cap, where that is unambiguous (full sats, employment from
  the configured cap's date); otherwise the notice without an amount."""
  window = {"eligible": input_.get("vaxaStodEligible"), "start": input_.get("vaxaStodStart"), "end": input_.get("vaxaStodEnd")}
  if not is_vaxa_stod_refund_month(window, input_["paymentDate"]):
    return None
  if avgifter_basis <= 0 or category not in ("standard", "youth"):
    return None
  label = VAXA_STOD_REFUND_STEP_LABEL
  window_input = {"vaxa_start": input_.get("vaxaStodStart") or "", "vaxa_end": input_.get("vaxaStodEnd") or ""}

  def without_amount(reason: str) -> dict[str, Any]:
    return {"refund": {"amount": None}, "step": _step(label, f"växa-stöd sänker inte avgiften; {reason}", window_input, None)}

  if category == "youth":
    return without_amount("beloppet beräknas inte här när ungdomsrabatt tillämpas")
  cap = config.get("avgifterVaxaStodCap")
  employment_start = input_.get("employmentStart")
  if cap is None or cap <= 0 or not employment_start:
    return without_amount("beloppet beräknas inte här")
  if employment_start < VAXA_STOD_CONFIGURED_CAP_FROM:
    return without_amount(f"beloppet beräknas inte här för anställningar före {VAXA_STOD_CONFIGURED_CAP_FROM}")

  refund_rate = js_math_round((_f(config["avgifterTotal"]) - _f(config["avgifterAlderspension"])) * 10000) / 10000
  refund_basis = min(avgifter_basis, cap)
  amount = _r(refund_basis * refund_rate)
  return {
    "refund": {"amount": amount},
    "step": _step(
      label,
      f"växa-stöd sänker inte avgiften; förväntad återbetalning {fmt_kr(refund_basis)} × {fmt_pct(refund_rate)} "
      + f"(avgifter utom ålderspensionsavgift, tak {fmt_kr(cap)}/mån)",
      {**window_input, "refund_basis": refund_basis, "refund_rate": refund_rate, "cap": cap},
      amount,
    ),
  }


def _js_parse_int(value: str) -> float:
  """parseInt(value) for the digit strings these callers slice (NaN when there are no leading digits)."""
  m = re.match(r"\s*([+-]?\d+)", value)
  return int(m.group(1)) if m else math.nan


def calculate_avgifter_rate(input_: dict[str, Any], config: dict[str, Any], payment_year: int) -> dict[str, Any]:
  """The arbetsgivaravgifter rate from F-skatt status and age (AvgifterCalculation). Växa-stöd plays no part."""
  avgifter_total = _f(config["avgifterTotal"])
  if input_["fSkattStatus"] == "f_skatt":
    return {
      "rate": 0,
      "amount": 0,
      "basis": 0,
      "category": "exempt",
      "steps": [_step("Avgiftskategori", "F-skatt: inga arbetsgivaravgifter", {}, None)],
    }

  try:
    pnr = decrypt_personnummer(input_["personnummer"])
  except Exception:
    return {
      "rate": avgifter_total,
      "amount": 0,
      "basis": 0,
      "category": "standard",
      "personnummerUnreadable": True,
      "steps": [_step("Avgiftskategori", f"Standard {fmt_pct(avgifter_total)} (personnummer kunde inte dekrypteras)", {}, None)],
    }

  age = calculate_age_at_year_start(pnr, payment_year)
  tier = avgift_age_tier(pnr, payment_year, config["reducedAvgiftAge"])
  if tier == "exempt":
    return {
      "rate": 0,
      "amount": 0,
      "basis": 0,
      "category": "exempt",
      "steps": [_step("Avgiftskategori", "Född 1937 eller tidigare: inga arbetsgivaravgifter", {"birth_year": _js_parse_int(pnr[:4])}, None)],
    }

  reduced_age = config["reducedAvgiftAge"]
  if tier == "reduced":
    reduced = _f(config["avgifterReduced65plus"])
    return {
      "rate": reduced,
      "amount": 0,
      "basis": 0,
      "category": "reduced_65plus",
      "steps": [
        _step(
          "Avgiftskategori",
          f"Ålder {_n(age)} år: reducerad avgift {fmt_pct(reduced)} (endast ålderspensionsavgift)",
          {"age": age, "threshold": reduced_age},
          None,
        )
      ],
    }

  # Ungdomsrabatt 2026-2027 (Prop. 2025/26:66): 18 but not 23 at årets ingång, 1 April 2026 - 30 September 2027.
  youth_rate = config.get("avgifterYouthRate")
  if youth_rate is not None and 18 <= age <= 22:
    month = _js_parse_int(input_["paymentDate"].split("-")[1])
    if (payment_year == 2026 and month >= 4) or (payment_year == 2027 and month <= 9):
      youth_cap = config.get("avgifterYouthSalaryCap")
      return {
        "rate": youth_rate,
        "amount": 0,
        "basis": 0,
        "category": "youth",
        "steps": [
          _step(
            "Avgiftskategori",
            f"Ungdomsrabatt (vid årets ingång {_n(age)} år): {fmt_pct(youth_rate)} på första {fmt_kr(youth_cap if youth_cap is not None else 0)}/mån",
            {"age_at_year_start": age, "cap": youth_cap if youth_cap is not None else 0},
            None,
          )
        ],
      }

  return {
    "rate": avgifter_total,
    "amount": 0,
    "basis": 0,
    "category": "standard",
    "steps": [_step("Avgiftskategori", f"Standard {fmt_pct(avgifter_total)}", {"age": age}, None)],
  }


def _is_jamkning_valid(valid_from: str | None, valid_to: str | None, payment_date: str) -> bool:
  if not valid_from or not valid_to:
    return False
  return valid_from <= payment_date <= valid_to
