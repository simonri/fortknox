"""Salaries: a run counts once, as its net pay on its payment date; the tax withheld and the arbetsgivaravgifter leave through the
skattekonto on the AGI's due date (tax.py reads them from here). What a salary payment order already pays of a run counts at the
order's date instead (payment_orders.py). Port of src/lib/forecast/adapters/salary.ts.

A month inside the horizon without a run is estimated, and says so: the last approved run repeated, or, for a company that has never
run payroll here, the monthly salaries of the employees with arbetsgivaravgifter at the year's statutory rate and the tax withheld
taken as 30 % of gross. Pension premiums and Fora are not estimated: they arrive as supplier invoices and count as payables."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.money import Number, from_double, round_ore, round_ore_double, to_double
from api.reports.forecast_adapters.repository import ForecastRepository
from api.reports.forecast_calendar import add_months, day_in_month, month_of, months_between
from api.reports.forecast_types import CashFlow, ForecastCaveat, ForecastWindow
from api.salary.next_run_period import DEFAULT_SALARY_PAY_DAY
from api.salary.payroll_config import load_payroll_config
from api.salary.work_schedule import degree_adjusted_monthly_salary

ESTIMATED_TAX_SHARE = 0.3
"""Tax withheld as a share of gross salary in an estimate made from the employee register alone. Only the split between pay day and
the AGI's due date depends on it: gross plus avgifter leave the bank either way."""

_UNPAID = ("draft", "review", "approved")
_ZERO = Decimal(0)


class SalaryTaxBasis(TypedDict):
  """What a month's pay sends through the skattekonto: tax withheld and arbetsgivaravgifter."""

  tax: Decimal
  avgifter: Decimal
  estimate: bool
  """From an estimate (a month without a run), not a calculated run."""


class SalaryResult(NamedTuple):
  flows: list[CashFlow]
  tax_basis: dict[str, SalaryTaxBasis]
  """Keyed by the month the pay goes out (the AGI's redovisningsperiod), YYYY-MM."""
  caveats: list[ForecastCaveat]


class LoadedSalaryInputs(NamedTuple):
  runs: list[dict[str, Any]]
  basis_run: dict[str, Any] | None
  employees: list[dict[str, Any]]
  pay_day: int | None
  avgifter_rate: Number | None
  caveats: list[ForecastCaveat]


class _MonthEstimate(NamedTuple):
  net: Decimal
  tax: Decimal
  avgifter: Decimal
  hourly: int


def _period_of(run: Mapping[str, Any]) -> str:
  return f"{run['period_year']}-{run['period_month']:02d}"


def _is_uncalculated_draft(run: Mapping[str, Any]) -> bool:
  """A draft nobody has calculated is not a run yet: its month is estimated."""
  return run["status"] == "draft" and not run["total_net"] > 0


def salary_flows(
  *,
  runs: Sequence[Mapping[str, Any]],
  basis_run: Mapping[str, Any] | None,
  employees: Sequence[Mapping[str, Any]],
  pay_day: int | None,
  avgifter_rate: Number | None,
  covered: Mapping[str, Decimal],
  window: ForecastWindow,
) -> SalaryResult:
  """salaryFlows. `basis_run`: the latest approved, paid or booked run that paid anything, for the estimate. `avgifter_rate`: the
  year's total arbetsgivaravgifter rate, e.g. 0.3142; None when not loaded. `covered`: salary_run_id -> what payment orders pay of
  its net."""
  today, end = window["today"], window["end"]
  flows: list[CashFlow] = []
  tax_basis: dict[str, SalaryTaxBasis] = {}
  caveats: list[ForecastCaveat] = []
  handled: set[str] = set()

  for run in runs:
    if run["status"] == "corrected" or _is_uncalculated_draft(run):
      continue
    handled.add(_period_of(run))
    month = month_of(run["payment_date"])
    draft = run["status"] == "draft"
    prior = tax_basis.get(month) or SalaryTaxBasis(tax=_ZERO, avgifter=_ZERO, estimate=False)
    tax_basis[month] = {
      "tax": round_ore(prior["tax"] + round_ore(run["total_tax"])),
      "avgifter": round_ore(prior["avgifter"] + round_ore(run["total_avgifter"])),
      "estimate": prior["estimate"] or draft,
    }
    if run["status"] not in _UNPAID or not today <= run["payment_date"] <= end:
      continue
    net = round_ore(to_double(run["total_net"]) - to_double(covered.get(run["id"], 0)))
    if net <= 0:
      continue
    flows.append(
      CashFlow(
        date=run["payment_date"],
        direction="out",
        amount=net,
        kind="known",
        source="salary_run",
        estimate=draft,
        counterparty=None,
        reference=_period_of(run),
        ref={"type": "salary_run", "id": run["id"]},
        confidence=None,
      )
    )

  estimated_months = 0
  hourly_left_out = 0
  for month in months_between(month_of(today), month_of(end)):
    pay_date = day_in_month(month, DEFAULT_SALARY_PAY_DAY if pay_day is None else pay_day)
    if not today <= pay_date <= end or month in handled:
      continue
    estimate = _estimate_month(month, basis_run, employees, avgifter_rate)
    if estimate is None:
      continue
    hourly_left_out = max(hourly_left_out, estimate.hourly)
    if estimate.net <= 0:
      continue
    estimated_months += 1
    tax_basis[month] = {"tax": estimate.tax, "avgifter": estimate.avgifter, "estimate": True}
    flows.append(
      CashFlow(
        date=pay_date,
        direction="out",
        amount=estimate.net,
        kind="derived",
        source="salary_estimate",
        estimate=True,
        counterparty=None,
        reference=month,
        ref=None,
        confidence=None,
      )
    )

  if estimated_months > 0:
    from_sv = (
      f"som den senaste lönekörningen ({_period_of(basis_run)})"
      if basis_run
      else "från de anställdas månadslön, med skatteavdraget satt till 30 % av bruttolönen"
    )
    from_en = f"as the latest run ({_period_of(basis_run)})" if basis_run else "from the employees' monthly salaries, with tax withheld taken as 30% of gross"
    caveats.append(
      {
        "code": "SALARY_ESTIMATED",
        "message_sv": f"Lön för {estimated_months} månad utan lönekörning är uppskattad {from_sv}. Pension och Fora räknas när fakturan kommer.",
        "message_en": f"Salary for {estimated_months} month(s) without a salary run is estimated {from_en}. Pension and Fora count when their invoice arrives.",
      }
    )
  if hourly_left_out > 0 and basis_run is None:
    caveats.append(
      {
        "code": "SALARY_HOURLY_NOT_ESTIMATED",
        "message_sv": f"{hourly_left_out} timanställd ingår inte i löneuppskattningen: timlönen beror på arbetade timmar.",
        "message_en": f"{hourly_left_out} hourly employee(s) are not in the salary estimate: hourly pay depends on hours worked.",
      }
    )
  return SalaryResult(flows, tax_basis, caveats)


def _estimate_month(
  month: str, basis_run: Mapping[str, Any] | None, employees: Sequence[Mapping[str, Any]], avgifter_rate: Number | None
) -> _MonthEstimate | None:
  if basis_run is not None:
    return _MonthEstimate(round_ore(basis_run["total_net"]), round_ore(basis_run["total_tax"]), round_ore(basis_run["total_avgifter"]), 0)
  if avgifter_rate is None:
    return None
  first, last = f"{month}-01", day_in_month(month, 31)
  employed = [
    e for e in employees if (not e["employment_start"] or e["employment_start"] <= last) and (not e["employment_end"] or e["employment_end"] >= first)
  ]
  monthly = [e for e in employed if e["salary_type"] == "monthly"]
  gross = 0.0
  for employee in monthly:
    gross += degree_adjusted_monthly_salary(employee["monthly_salary"], employee["employment_degree"])
  gross = round_ore_double(gross)
  hourly = len(employed) - len(monthly)
  if gross <= 0:
    return _MonthEstimate(_ZERO, _ZERO, _ZERO, hourly)
  tax = round_ore_double(gross * ESTIMATED_TAX_SHARE)
  return _MonthEstimate(round_ore(gross - tax), from_double(tax), round_ore(gross * to_double(avgifter_rate)), hourly)


async def load_salary_inputs(session: AsyncSession, company_id: UUID | str, window: ForecastWindow) -> LoadedSalaryInputs:
  repository = ForecastRepository(session, company_id)
  # Two months back: a run paid then still has its AGI due inside the horizon.
  runs = await repository.salary_runs_paid_from(f"{add_months(month_of(window['today']), -2)}-01")
  basis_run = await repository.latest_paying_salary_run()
  employees = await repository.active_employees()
  avgifter_rate: Number | None = None
  caveats: list[ForecastCaveat] = []
  # The rate only matters for an estimate from the employee register.
  if basis_run is None and employees:
    year = int(window["today"][:4])
    try:
      async with session.begin_nested():
        # A fraction (0.3142), as the calculation engine multiplies it.
        avgifter_rate = (await load_payroll_config(session, year))["avgifterTotal"]
    except Exception:
      caveats.append(
        {
          "code": "SALARY_RATES_MISSING",
          "message_sv": f"Arbetsgivaravgifterna för {year} saknas, så lön för månader utan lönekörning kunde inte uppskattas.",
          "message_en": f"The employer contribution rates for {year} are missing, so salary for months without a salary run could not be estimated.",
        }
      )
  return LoadedSalaryInputs(runs, basis_run, employees, await repository.salary_pay_day(), avgifter_rate, caveats)
