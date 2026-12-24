"""The day-valued semesterlöneskuld as of a date, per employee (port of src/lib/salary/vacation-liability-valuation.ts,
ported early by salary.delta.11): K2 punkt 17.10, calculated individually, lagstadgade arbetsgivaravgifter included.
Read-only: it books nothing.

One valuation for every reader that needs the liability as it stands: the Semesterskuld report's computed column, the
remeasurement a salary run books under the 'remeasure' method, and the standalone "stäm av per datum"
(vacation_liability_remeasure). The semesterårsavslut values the same days through the same pure pieces
(vacation_liability_days, day_value_sek, liability_avgifter_rate), so a remeasured company's close finds next to no
drift.

Days per employee: the vacation year containing the date, derived the way the vacation ledger derives it
(derive_vacation_ledger_row) but from the runs that count by the date, plus the paid days left in earlier years not
closed yet. A run counts when it is booked (or is the run being booked, `in_flight_run_id`) and either was paid on or
before the date or deducts leave that ended on or before it. The stored ledger counts every booked run whatever the
date, so a valuation of a past date would otherwise subtract leave taken after it.

SEK under sammalöneregeln: days x day_value_sek at the company's vacation_day_value convention, plus the semesterlön of
the rörliga lönedelar still unpaid (Semesterlagen 16 a § tredje stycket). Under procentregeln: the days owed at the
earning year's day value and the running intjänandeår's semesterlön (procentregeln_liability, 16 b §); the estimate from
today's pay only where Fortknox lacks the pay. Avgifter: each employee's age-tier rate of the year after the date.
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso
from api.common.invariants.iso_date import is_sane_date_string
from api.money import round_ore_double, sum_ore, to_double
from api.salary.account_mapping import SalaryAccountContext, VacationLiabilityChangeAccount, vacation_liability_change_account
from api.salary.calculation_policy import VacationDayValue, vacation_day_value_policy_from
from api.salary.deviation_period import run_deviation_window
from api.salary.procentregeln_liability import load_procentregeln_liability_values, procentregeln_liability_sek
from api.salary.rows import DbResult, attempt, json_rows
from api.salary.semesterberedning import day_value_sek
from api.salary.vacation_category import remaining_saved_days, sum_days
from api.salary.vacation_ledger import OPENING_COLUMNS, derive_vacation_ledger_row, ledger_run_rows
from api.salary.vacation_liability_days import VacationLiabilityDays, liability_avgifter_rate, liability_settlement_year, vacation_liability_days
from api.salary.vacation_pay_rate import resolve_vacation_pay_rate
from api.salary.vacation_year import VacationYearBasis, get_vacation_year_start
from api.salary.variable_vacation_pay import VariableVacationPayWindow, load_variable_pay_runs, previous_vacation_year_start, variable_vacation_pay_owed


class VacationLiabilityEmployeeValue(TypedDict):
  """liability_change_account: 7090 arbetare, 7290 everyone else, where a change of the liability books.
  default_dimensions: the cost side's bag of a remeasurement. valued_days: the days priced at day_value_sek, every owed
  day except the procentregeln days of the running intjänandeår that earning_sek values instead. day_value_basis:
  whether a procentregeln value rests on the earning year's pay (16 b §) or on today's; always 'current_pay' under
  sammalöneregeln."""

  employee_id: str
  employee_name: str
  vacation_rule: str
  liability_change_account: VacationLiabilityChangeAccount
  default_dimensions: dict[str, str] | None
  days: VacationLiabilityDays
  day_value_sek: float
  valued_days: float
  earning_sek: float
  day_value_basis: Literal["earning_year", "current_pay"]
  variable_vacation_pay_sek: float
  computed_liability_sek: float
  avgifter_rate: float
  computed_avgifter_sek: float


class VacationLiabilityTotals(TypedDict):
  computed_liability: float
  computed_avgifter: float


class VacationLiabilityValuation(TypedDict):
  """vacation_year_start: first day of the vacation year containing the date. settlement_year: the year whose avgifter
  rates the liability carries (liability_settlement_year)."""

  as_of_date: str
  basis: VacationYearBasis
  vacation_year_start: str
  day_value_policy: VacationDayValue
  settlement_year: int
  rows: list[VacationLiabilityEmployeeValue]
  totals: VacationLiabilityTotals


def _counts_by_date(row: Mapping[str, Any], as_of_date: str, in_flight_run_id: str | None) -> bool:
  """Booked, or the run being booked, and paid or with its leave over by the date."""
  run = row["salary_run"]
  if run["status"] != "booked" and run["id"] != in_flight_run_id:
    return False
  return run["payment_date"] <= as_of_date or run_deviation_window(run).end <= as_of_date


def _rows(result: DbResult) -> list[dict[str, Any]]:
  if result.error is not None:
    raise result.error
  return json_rows(result)


async def compute_vacation_liability(
  session: AsyncSession, company_id: Any, as_of_date: str, *, in_flight_run_id: str | None = None
) -> VacationLiabilityValuation:
  """A failed read raises."""
  if not is_sane_date_string(as_of_date):
    raise ValueError(f"Invalid as-of date: {as_of_date}")
  in_flight_run_id = str(in_flight_run_id) if in_flight_run_id is not None else None

  settings = _rows(
    await attempt(
      session, "SELECT salary_vacation_year_basis, salary_calculation_policy FROM company_settings WHERE company_id = :c LIMIT 1", {"c": company_id}
    )
  )
  stored = settings[0] if settings else {}
  basis: VacationYearBasis = "statutory_apr_mar" if stored.get("salary_vacation_year_basis") == "statutory_apr_mar" else "calendar"
  day_value_policy = vacation_day_value_policy_from(stored.get("salary_calculation_policy"))
  year_start = get_vacation_year_start(as_of_date, basis)
  settlement_year = liability_settlement_year(as_of_date)

  roster = _rows(
    await attempt(
      session,
      """
        SELECT id, first_name, last_name, employment_type, personnel_category, personnummer, default_dimensions, vacation_rule, vacation_days_per_year,
               vacation_days_saved, vacation_pay_rate, semestertillagg_rate, salary_type, monthly_salary, employment_degree, hourly_rate, hours_per_week,
               workdays_per_week, employment_start, employment_end
        FROM employees
        WHERE company_id = :c AND is_active = true AND vacation_rule NOT IN ('none', 'semesterersattning')
        ORDER BY last_name, id
      """,
      {"c": company_id},
    )
  )
  rows: list[VacationLiabilityEmployeeValue] = []
  if roster:
    ledger_rows = _rows(
      await attempt(
        session,
        "SELECT employee_id, vacation_year_start, status, saved_days, forced_payout_days FROM employee_vacation_balances "
        + "WHERE company_id = :c AND vacation_year_start <= CAST(:y AS text)::date ORDER BY id",
        {"c": company_id, "y": year_start},
      )
    )
    opening_by_employee = {
      o["employee_id"]: o
      for o in _rows(await attempt(session, f"SELECT {OPENING_COLUMNS} FROM employee_opening_balances WHERE company_id = :c", {"c": company_id}))
    }
    runs = _rows(await ledger_run_rows(session, company_id))
    if in_flight_run_id is not None:
      runs += _rows(await ledger_run_rows(session, company_id, run_id=in_flight_run_id))
    counted = [row for row in runs if _counts_by_date(row, as_of_date, in_flight_run_id)]

    # Rörliga lönedelar (sammalöneregeln only): payslips paid from the previous vacation year's start up to and
    # including the date.
    previous_start = previous_vacation_year_start(year_start)
    day_after = add_days_iso(as_of_date, 1)
    variable_runs = await load_variable_pay_runs(
      session, company_id=company_id, employee_ids=[e["id"] for e in roster if e["vacation_rule"] == "sammaloneregeln"], from_=previous_start, to=day_after
    )
    procent_values = await load_procentregeln_liability_values(
      session,
      company_id=company_id,
      basis=basis,
      as_of_date=as_of_date,
      employees=[e for e in roster if e["vacation_rule"] == "procentregeln"],
      in_flight_run_id=in_flight_run_id,
    )

  for emp in roster:
    opening = opening_by_employee.get(emp["id"])
    own_runs = [r for r in counted if r["employee_id"] == emp["id"]]
    own_rows = [r for r in ledger_rows if r["employee_id"] == emp["id"]]

    def derive(year: str, seed_row: dict[str, Any] | None, emp: dict[str, Any] = emp, opening: Any = opening, own_runs: Any = own_runs) -> dict[str, Any]:
      return derive_vacation_ledger_row(
        basis=basis, year_start=year, as_of_date=as_of_date, employee=emp, opening=opening, seed_row=seed_row, booked_runs=own_runs
      )

    current = derive(year_start, next((r for r in own_rows if r["vacation_year_start"] == year_start), None))
    # Earlier years still open: their paid days are owed until the close saves them or lets them lapse. Their sparade
    # dagar are not added: the running year's row carries the saved seed.
    unclosed_year_days: float = 0
    for prior in own_rows:
      if prior["status"] != "open" or prior["vacation_year_start"] >= year_start:
        continue
      derived = derive(prior["vacation_year_start"], prior)
      unclosed_year_days += max(0, derived["entitled_days"] - derived["taken_days"])

    days_per_year = to_double(emp["vacation_days_per_year"])
    days = vacation_liability_days(
      basis=basis,
      year_start=year_start,
      as_of_date=as_of_date,
      entitled_days=current["entitled_days"],
      taken_days=current["taken_days"],
      saved_days=sum_days(remaining_saved_days(current["saved_days"], current["saved_days_taken"])),
      vacation_days_per_year=days_per_year,
      employment_start=emp["employment_start"],
      employment_end=emp["employment_end"],
      unclosed_year_days=unclosed_year_days,
    )

    estimate = day_value_sek(emp, day_value_policy)
    if emp["vacation_rule"] == "procentregeln":
      procent = procentregeln_liability_sek(days, procent_values.get(emp["id"]), estimate)
      day_value, valued_days, liability = procent.day_value, procent.valued_days, procent.liability
      earning_sek = round_ore_double(liability - round_ore_double(valued_days * day_value))
      from_earning_year = procent.from_earning_year
      variable_vacation_pay: float = 0
    else:
      variable_vacation_pay = (
        variable_vacation_pay_owed(
          runs=[r for r in variable_runs.get(emp["id"], []) if r.status == "booked" or r.salary_run_id == in_flight_run_id],
          rate=resolve_vacation_pay_rate(days_per_year, emp["vacation_pay_rate"]),
          window=VariableVacationPayWindow(earned_from=previous_start, earned_to=day_after, paid_from=year_start, paid_to=day_after, split_at=year_start),
        ).unpaid
        if emp["vacation_rule"] == "sammaloneregeln"
        else 0
      )
      day_value, valued_days, earning_sek, from_earning_year = estimate, days["total_days"], 0, False
      liability = round_ore_double(days["total_days"] * day_value + variable_vacation_pay)
    rate = liability_avgifter_rate(emp["personnummer"], settlement_year)
    rows.append(
      {
        "employee_id": emp["id"],
        "employee_name": f"{emp['first_name']} {emp['last_name']}",
        "vacation_rule": emp["vacation_rule"],
        "liability_change_account": vacation_liability_change_account(SalaryAccountContext(emp["employment_type"], emp["personnel_category"])),
        "default_dimensions": emp["default_dimensions"],
        "days": days,
        "day_value_sek": day_value,
        "valued_days": valued_days,
        "earning_sek": earning_sek,
        "day_value_basis": "earning_year" if from_earning_year else "current_pay",
        "variable_vacation_pay_sek": variable_vacation_pay,
        "computed_liability_sek": liability,
        "avgifter_rate": rate,
        "computed_avgifter_sek": round_ore_double(liability * rate),
      }
    )

  return {
    "as_of_date": as_of_date,
    "basis": basis,
    "vacation_year_start": year_start,
    "day_value_policy": day_value_policy,
    "settlement_year": settlement_year,
    "rows": rows,
    "totals": {
      "computed_liability": to_double(sum_ore(r["computed_liability_sek"] for r in rows)),
      "computed_avgifter": to_double(sum_ore(r["computed_avgifter_sek"] for r in rows)),
    },
  }
