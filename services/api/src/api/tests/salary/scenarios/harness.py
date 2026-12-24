"""Engine wiring for the runnable payslip scenarios (port of Accounted's
src/lib/salary/__tests__/scenarios/harness.ts).

Calls the public pure functions in the order api.salary.run_calculation calls them (absence derivation, vacation-day
pricing, calculate_salary) with the same argument shapes: the degree-adjusted salary for deductions, the schedule's day
divisor and hours, the company policy. Only the database is skipped. Nothing here computes an expected figure.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from api.salary.calculation_engine import calculate_salary
from api.salary.calculation_policy import parse_policy
from api.salary.derive_absence_line_items import derive_absence_line_items
from api.salary.tax_tables_fallback import FALLBACK_TAX_TABLES_2026
from api.salary.vacation_days_pay import (
  DerivedVacationPayRow,
  ProcentregelnBasisPayslip,
  VacationDaysOff,
  VacationPayReason,
  derive_vacation_days_pay,
  paid_like_days_off,
  procentregeln_day_value,
)
from api.salary.vacation_net_days import paid_days_per_day_off
from api.salary.work_schedule import daily_divisor, degree_adjusted_monthly_salary, scheduled_hours_per_day
from api.tests.salary.engine_support import CONFIG_2026


def tax_rates_2026(table: int, column: int) -> list[dict[str, Any]]:
  """Skatteverket's 2026 monthly tables as the engine reads them (api.salary.tax_tables._fallback_rates)."""
  return [
    {
      "tableYear": 2026,
      "tableNumber": table,
      "columnNumber": column,
      "incomeFrom": row[0],
      "incomeTo": row[1] or 9999999,
      **({"kind": "percent", "taxPercent": row[column + 1]} if row[8] == 1 else {"kind": "amount", "taxAmount": row[column + 1]}),
    }
    for row in FALLBACK_TAX_TABLES_2026.get(table, ())
  ]


# Scenario input shapes


@dataclass(frozen=True, slots=True, kw_only=True)
class EmployeeSpec:
  """monthly_salary is employees.monthly_salary, the FULL-TIME salary; hours_per_week are the scheduled hours, already
  at the employment degree; personnummer is 12 digits, plaintext (decrypt_personnummer is identity in the scenario
  tests)."""

  salary_type: Literal["monthly", "hourly"]
  monthly_salary: float
  personnummer: str
  tax_table: int | None
  vacation_rule: Literal["procentregeln", "sammaloneregeln", "none", "semesterersattning"]
  employment_start: str
  employment_end: str | None = None
  employment_degree: float = 100
  hourly_rate: float | None = None
  hours_worked: float | None = None
  hours_per_week: float = 40
  workdays_per_week: float = 5
  tax_column: int = 1
  vacation_days_per_year: float = 25
  semestertillagg_rate: float = 0.0043
  vacation_pay_rate: float | None = None


@dataclass(frozen=True, slots=True)
class PayPeriod:
  start: str
  end: str
  payment_date: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AbsenceInputs:
  period_days: Sequence[dict[str, Any]]
  lookback_sick_days: Sequence[dict[str, Any]] = ()
  vab_days_ytd: float = 0
  parental_days_ytd: float = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class VacationInputs:
  """Days-only vacation lines on the payslip, and the earning year's payslips for procentregeln."""

  days: VacationDaysOff
  basis: Literal["calendar", "statutory_apr_mar"] = "calendar"
  basis_payslips: Sequence[ProcentregelnBasisPayslip] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class PayslipInputs:
  """lines are manual lines (bonus, benefit, semesterersättning, nettolöneavdrag) in the engine's shape."""

  employee: EmployeeSpec
  period: PayPeriod
  policy: Mapping[str, str] = field(default_factory=dict)
  absence: AbsenceInputs | None = None
  vacation: VacationInputs | None = None
  lines: Sequence[dict[str, Any]] = ()
  round_net_to_whole_krona: bool = False


@dataclass(frozen=True, slots=True)
class PayslipRun:
  result: dict[str, Any]
  absence: dict[str, Any]
  vacation_rows: list[DerivedVacationPayRow]


def sick_day(day: str, hours: float = 8) -> dict[str, Any]:
  return {"absence_date": day, "absence_type": "sick", "hours": hours}


# Runner


def _vacation_rows(emp: EmployeeSpec, payment_date: str, vacation: VacationInputs, monthly_at_degree: float) -> list[DerivedVacationPayRow]:
  priced = derive_vacation_days_pay(
    vacation_rule=emp.vacation_rule,
    salary_type=emp.salary_type,
    monthly_salary=monthly_at_degree,
    semestertillagg_rate=emp.semestertillagg_rate,
    daily_divisor=daily_divisor(emp.workdays_per_week),
    paid_days_per_day_off=paid_days_per_day_off(emp.vacation_days_per_year, emp.workdays_per_week),
    days=vacation.days,
    procentregeln_value=procentregeln_day_value(
      payment_date=payment_date,
      basis=vacation.basis,
      employment_start=emp.employment_start,
      employment_end=emp.employment_end,
      vacation_days_per_year=emp.vacation_days_per_year,
      vacation_pay_rate=emp.vacation_pay_rate,
      payslips=vacation.basis_payslips,
    )
    if emp.vacation_rule == "procentregeln" and paid_like_days_off(vacation.days) > 0
    else None,
  )
  if isinstance(priced, VacationPayReason):
    raise AssertionError(f"vacation days refused: {priced.en}")
  return priced.rows


def run_payslip(inputs: PayslipInputs) -> PayslipRun:
  emp = inputs.employee
  hourly = emp.salary_type == "hourly"
  policy = parse_policy(dict(inputs.policy))
  monthly_at_degree = 0 if hourly else degree_adjusted_monthly_salary(emp.monthly_salary, emp.employment_degree)

  registered = inputs.absence or AbsenceInputs(period_days=())
  lookback = list(registered.lookback_sick_days)
  absence = derive_absence_line_items(
    monthly_salary=monthly_at_degree,
    salary_type=emp.salary_type,
    hourly_rate=emp.hourly_rate if hourly else None,
    payroll_config=CONFIG_2026,
    period_days=list(registered.period_days),
    lookback_sick_dates=[d["absence_date"] for d in lookback],
    lookback_sick_days=lookback,
    vab_days_ytd=registered.vab_days_ytd,
    parental_days_pregnancy_ytd=registered.parental_days_ytd,
    daily_divisor=daily_divisor(emp.workdays_per_week),
    hours_per_day=scheduled_hours_per_day(emp.hours_per_week, emp.workdays_per_week),
    hours_per_week=emp.hours_per_week,
    workdays_per_week=emp.workdays_per_week,
    calculation_policy=policy,
    period_start=inputs.period.start,
    period_end=inputs.period.end,
    context_days=[],
  )
  line_items: list[dict[str, Any]] = [
    *inputs.lines,
    *(
      {
        "itemType": li["item_type"],
        "amount": li["amount"],
        "isTaxable": li["is_taxable"],
        "isAvgiftBasis": li["is_avgift_basis"],
        "isVacationBasis": li["is_vacation_basis"],
        "isGrossDeduction": li["is_gross_deduction"],
        "isNetDeduction": False,
      }
      for li in absence["lineItems"]
    ),
  ]

  vacation_rows = _vacation_rows(emp, inputs.period.payment_date, inputs.vacation, monthly_at_degree) if inputs.vacation else []
  line_items.extend(
    {
      "itemType": "vacation",
      "amount": row.amount,
      "isTaxable": True,
      "isAvgiftBasis": True,
      "isVacationBasis": row.is_deduction,
      "isGrossDeduction": row.is_deduction,
      "isNetDeduction": False,
    }
    for row in vacation_rows
  )

  result = calculate_salary(
    {
      "employmentType": "employee",
      "salaryType": emp.salary_type,
      "monthlySalary": 0 if hourly else emp.monthly_salary,
      "hourlyRate": emp.hourly_rate,
      "hoursWorked": emp.hours_worked,
      "employmentDegree": emp.employment_degree,
      "taxTableNumber": emp.tax_table,
      "taxColumn": emp.tax_column,
      "isSidoinkomst": False,
      "jamkningPercentage": None,
      "jamkningValidFrom": None,
      "jamkningValidTo": None,
      "fSkattStatus": "a_skatt",
      "personnummer": emp.personnummer,
      "paymentDate": inputs.period.payment_date,
      "vacationRule": emp.vacation_rule,
      "vacationDaysPerYear": emp.vacation_days_per_year,
      "semestertillaggRate": emp.semestertillagg_rate,
      "vacationPayRate": emp.vacation_pay_rate,
      "qualifyingAbsenceHours": absence["qualifyingAbsenceHours"] or None,
      "dailyDivisor": daily_divisor(emp.workdays_per_week),
      "vaxaStodEligible": False,
      "vaxaStodStart": None,
      "vaxaStodEnd": None,
      "lineItems": line_items,
      "periodStart": inputs.period.start,
      "periodEnd": inputs.period.end,
      "employmentStart": emp.employment_start,
      "employmentEnd": emp.employment_end,
      "roundNetToWholeKrona": inputs.round_net_to_whole_krona,
      "calculationPolicy": policy,
    },
    CONFIG_2026,
    tax_rates_2026(emp.tax_table, emp.tax_column) if emp.tax_table else [],
  )
  return PayslipRun(result, absence, vacation_rows)
