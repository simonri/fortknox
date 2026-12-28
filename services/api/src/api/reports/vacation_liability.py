"""Semesterlöneskuld per employee (port of src/lib/reports/vacation-liability.ts): BFNAR 2016:10 kap 16 asks for the liability per
employee, not as a lump sum.

SEK is the specification of the booked 2920/2940 balance on a date, built the way the books build it: each run's accrual credits
2920 and is never relieved when vacation is taken; the semesterårsavslut trues the balance up to the day-valued liability at the
vacation-year end. So it is the latest closed year's computed liability plus every accrual booked after that year end, or, before
any close, the cutover opening liability plus every accrual so far. A company that books the liability at its day value has a later
anchor: each remeasurement set 2920/2940 to the computed liability on its date, and a remeasured run adds no accrual.

Beside it stands the computed liability (compute_vacation_liability): what 2920/2940 should hold. The difference is what a
remeasurement would book. Doubles, as the whole salary module."""

import re
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.iso_date import is_sane_date_string
from api.money import js_math_round, round_ore_double
from api.salary.account_mapping import SalaryAccountContext, vacation_liability_change_account
from api.salary.rows import attempt, json_rows
from api.salary.vacation_category import day_before, remaining_saved_days, sum_days
from api.salary.vacation_ledger import compute_entitled_days, get_vacation_year_basis
from api.salary.vacation_liability_valuation import compute_vacation_liability
from api.salary.vacation_net_days import paid_days_as_days_off, paid_days_per_day_off, stored_paid_days_per_day_off
from api.salary.vacation_year import get_vacation_year_bounds, get_vacation_year_start

_STANDARD_RATE = 0.3142

_CLOSURES = "SELECT vacation_year_start, report, closed_at FROM vacation_year_closures WHERE company_id = :c ORDER BY vacation_year_start DESC"

# Employees on 'none' or 'semesterersattning' build up no semesterlöneskuld.
_EMPLOYEES = """
  SELECT id, first_name, last_name, personnummer_last4, employment_type, personnel_category, employment_start, vacation_rule,
         vacation_days_per_year, vacation_days_saved, workdays_per_week
  FROM employees
  WHERE company_id = :c AND is_active = true AND vacation_rule NOT IN ('none', 'semesterersattning')
  ORDER BY last_name, id
"""

# By payment_date: every salary verifikat, the 2920 accrual included, is booked on it.
_BOOKED_PAYSLIPS = """
  SELECT p.employee_id, p.salary_run_id, r.payment_date, p.vacation_accrual, p.vacation_accrual_avgifter, p.avgifter_rate, p.vacation_days_taken,
         p.vacation_paid_days_per_day_off
  FROM salary_run_employees p JOIN salary_runs r ON r.id = p.salary_run_id
  WHERE p.company_id = :c AND r.status = 'booked' AND r.payment_date <= CAST(CAST(:as_of AS text) AS date)
    AND (CAST(:after AS text) IS NULL OR r.payment_date > CAST(CAST(:after AS text) AS date))
  ORDER BY p.id
"""

_LEDGER = """
  SELECT employee_id, entitled_days, taken_days, saved_days, saved_days_taken FROM employee_vacation_balances
  WHERE company_id = :c AND vacation_year_start = CAST(CAST(:year_start AS text) AS date)
"""

_OPENINGS = """
  SELECT employee_id, vacation_paid_days_remaining, vacation_saved_days_by_year, opening_semester_liability, opening_semester_liability_avgifter,
         opening_advance_vacation_debt
  FROM employee_opening_balances WHERE company_id = :c AND cutover_date <= CAST(CAST(:as_of AS text) AS date)
"""

_REMEASUREMENTS = """
  SELECT m.as_of_date, m.created_at, m.kind, m.salary_run_id, m.journal_entry_id, m.report, r.status AS run_status, e.status AS entry_status
  FROM vacation_liability_remeasurements m
  LEFT JOIN salary_runs r ON r.id = m.salary_run_id
  LEFT JOIN journal_entries e ON e.id = m.journal_entry_id
  WHERE m.company_id = :c AND m.as_of_date <= CAST(CAST(:as_of AS text) AS date)
  ORDER BY m.as_of_date DESC, m.created_at DESC
"""


def _r(x: float) -> float:
  return js_math_round(x * 100) / 100


async def _required(session: AsyncSession, statement: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  found = await attempt(session, statement, params)
  if found.error is not None:
    raise found.error
  return json_rows(found)


async def _optional(session: AsyncSession, statement: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """A failed read counts as no rows, as the TS never looked at its error."""
  found = await attempt(session, statement, params)
  return json_rows(found) if found.error is None else []


def _remeasurement_stands(row: Mapping[str, Any]) -> bool:
  """Its run is booked (a corrected run's vouchers were reversed) and its verifikat, if it had one, is posted. A standalone one
  without a verifikat never moved the books."""
  if row["salary_run_id"] and row["run_status"] != "booked":
    return False
  if row["journal_entry_id"]:
    return row["entry_status"] == "posted"
  return row["kind"] == "salary_run"


def _by_employee(report: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
  return {row["employee_id"]: row for row in (report or {}).get("rows") or []}


def _camel(key: str) -> str:
  return re.sub(r"_([a-z])", lambda m: m[1].upper(), key)


def _camelized(row: Mapping[str, Any]) -> dict[str, Any]:
  return {_camel(key): value for key, value in row.items()}


async def generate_vacation_liability(session: AsyncSession, company_id: UUID | str, as_of: str) -> dict[str, Any]:
  """generateVacationLiability: the VacationLiabilityReport as of a date (YYYY-MM-DD), its keys as the wire spells them. The days
  are those of the vacation year containing the date, under the company's vacation-year basis."""
  spec = await generate_booked_vacation_spec(session, company_id, as_of)
  valuation = await compute_vacation_liability(session, company_id, as_of)
  return _merge_computed_liability(spec, valuation)


def _merge_computed_liability(spec: Mapping[str, Any], valuation: Mapping[str, Any]) -> dict[str, Any]:
  by_employee = {row["employee_id"]: row for row in valuation["rows"]}
  rows = []
  for row in spec["rows"]:
    value = by_employee.get(row["employee_id"], {})
    rows.append(
      row
      | {
        "computed_liability": value.get("computed_liability_sek", 0),
        "computed_avgifter": value.get("computed_avgifter_sek", 0),
        "liability_days": value.get("valued_days", 0),
        "day_value": value.get("day_value_sek", 0),
        "variable_pay": value.get("variable_vacation_pay_sek", 0),
        "earning_pay": value.get("earning_sek", 0),
        "day_value_estimated": value.get("vacation_rule") == "procentregeln" and value["day_value_basis"] == "current_pay",
      }
    )
  liability = round_ore_double(sum(row["computed_liability"] for row in rows))
  avgifter = round_ore_double(sum(row["computed_avgifter"] for row in rows))
  totals = spec["totals"] | {"computed_liability": liability, "computed_avgifter": avgifter, "computed_total": round_ore_double(liability + avgifter)}
  return _camelized(spec) | {"rows": [_camelized(row) for row in rows], "totals": _camelized(totals)}


async def generate_booked_vacation_spec(session: AsyncSession, company_id: UUID | str, as_of: str) -> dict[str, Any]:
  """generateBookedVacationSpec: the booked specification alone, the computed columns at zero. The remeasurement reads its `rows`
  (api.salary.vacation_liability_plan.BookedVacationSpecRow) as each employee's share of what 2920/2940 hold."""
  # Every window below is cut at this date: refused up front, it cannot misstate the liability.
  if not is_sane_date_string(as_of):
    raise ValueError(f"Invalid as-of date: {as_of}")
  c = {"c": company_id}
  basis = await get_vacation_year_basis(session, company_id)
  year_start = get_vacation_year_start(as_of, basis)

  # The latest vacation year closed on or before the date: 2920/2940 were trued up to its frozen liability at its year end.
  closures = [row | {"end": day_before(get_vacation_year_bounds(row["vacation_year_start"])["end"])} for row in await _required(session, _CLOSURES, c)]
  closure = next((row for row in closures if row["end"] <= as_of), None)
  employees = await _required(session, _EMPLOYEES, c)
  payslips = await _required(session, _BOOKED_PAYSLIPS, c | {"as_of": as_of, "after": closure["end"] if closure else None})

  # The persisted balance of the vacation year, open or closed, is authoritative for days: it folded in the cutover seed, legacy
  # saved days and the booked runs.
  ledger_by_employee = {row["employee_id"]: row for row in await _optional(session, _LEDGER, c | {"year_start": year_start})}
  # A mid-year switcher's liability arrived through SIE opening balances on 2920/2940. The förskottsskuld is carried from the cutover
  # on: it is written off after five years or settled at termination (Semesterlagen 29 a §), never by a close.
  opening_by_employee = {row["employee_id"]: row for row in await _optional(session, _OPENINGS, c | {"as_of": as_of})}

  remeasurements = await _optional(session, _REMEASUREMENTS, c | {"as_of": as_of})
  remeasured_runs = {row["salary_run_id"] for row in remeasurements if row["salary_run_id"]}
  anchor = next((row for row in remeasurements if _remeasurement_stands(row)), None)
  if anchor and closure and (anchor["as_of_date"], anchor["created_at"] or "") <= (closure["end"], closure["closed_at"] or ""):
    anchor = None

  accruals: dict[str, dict[str, float]] = {}
  for slip in payslips:
    current = accruals.setdefault(slip["employee_id"], {"accrual": 0, "avgifter": 0, "days_taken": 0, "rate": _STANDARD_RATE})
    # A remeasured run's vacation verifikat was the remeasurement: its accrual never reached 2920.
    if slip["salary_run_id"] not in remeasured_runs and (anchor is None or slip["payment_date"] > anchor["as_of_date"]):
      current["accrual"] += slip["vacation_accrual"]
      current["avgifter"] += slip["vacation_accrual_avgifter"]
    # In paid days like the ledger: the payslip's own factor (12 a §).
    if slip["payment_date"] >= year_start:
      current["days_taken"] += slip["vacation_days_taken"] * stored_paid_days_per_day_off(slip["vacation_paid_days_per_day_off"])
    current["rate"] = slip["avgifter_rate"]

  closed_rows, remeasured_rows = _by_employee(closure and closure["report"]), _by_employee(anchor and anchor["report"])

  def booked_base(employee_id: str) -> tuple[float, float]:
    """What 2920 and 2940 held for the employee at the anchor: the remeasurement, else the close, else the cutover opening."""
    if anchor:
      row = remeasured_rows.get(employee_id, {})
      return row.get("computed_liability_sek") or 0, row.get("computed_avgifter_sek") or 0
    if closure:
      row = closed_rows.get(employee_id, {})
      liability = row.get("computed_liability_sek") or 0
      # At the age-tier rate the close used, rounded per employee as the close sums it.
      return liability, _r(liability * (row.get("avgifter_rate") or 0))
    row = opening_by_employee.get(employee_id, {})
    return row.get("opening_semester_liability") or 0, row.get("opening_semester_liability_avgifter") or 0

  def row_of(employee: Mapping[str, Any]) -> dict[str, Any]:
    booked, opening, ledger = (found.get(employee["id"]) for found in (accruals, opening_by_employee, ledger_by_employee))
    base_amount, base_avgifter = booked_base(employee["id"])
    accrued_amount = _r((booked["accrual"] if booked else 0) + base_amount)
    accrued_avgifter = _r((booked["avgifter"] if booked else 0) + base_avgifter)
    if ledger:
      taken, entitled = ledger["taken_days"], ledger["entitled_days"]
      remaining = entitled - taken
      # Seeded sparade dagar less what 'saved' vacation lines consumed.
      saved = sum_days(remaining_saved_days(ledger["saved_days"], ledger["saved_days_taken"]))
    else:
      taken = booked["days_taken"] if booked else 0
      entitled = compute_entitled_days(basis, year_start, employee["vacation_days_per_year"], employee["employment_start"])
      # From the imported balance when there is one: the previous system already used part of the year.
      remaining = (opening["vacation_paid_days_remaining"] or 0 if opening else entitled) - taken
      saved = employee["vacation_days_saved"] + sum(float(days or 0) for days in ((opening or {}).get("vacation_saved_days_by_year") or {}).values())
    factor = paid_days_per_day_off(employee["vacation_days_per_year"], employee["workdays_per_week"])
    advance_debt = _r((opening or {}).get("opening_advance_vacation_debt") or 0)
    return {
      "employee_id": employee["id"],
      "employee_name": f"{employee['first_name']} {employee['last_name']}",
      "personnummer_last4": employee["personnummer_last4"],
      "vacation_rule": employee["vacation_rule"],
      "employment_start": employee["employment_start"],
      "vacation_days_entitled": entitled,
      "vacation_days_taken": taken,
      "vacation_days_remaining": remaining,
      # As days off at today's schedule (12 a §); None at five days a week or more, where the two are the same.
      "vacation_days_off_remaining": None if factor == 1 else paid_days_as_days_off(remaining, factor),
      "vacation_days_saved": saved,
      "accrued_amount": accrued_amount,
      "accrued_avgifter": accrued_avgifter,
      "computed_liability": 0,
      "computed_avgifter": 0,
      "liability_days": 0,
      "day_value": 0,
      "variable_pay": 0,
      "earning_pay": 0,
      "day_value_estimated": False,
      "avgifter_rate": (booked and booked["rate"]) or _STANDARD_RATE,
      "advance_vacation_debt": advance_debt,
      # Gross: a receivable is never netted against a liability on the balance sheet (ÅRL 2 kap 4 §). The net is information.
      "total_liability": _r(accrued_amount + accrued_avgifter),
      "net_liability": _r(accrued_amount + accrued_avgifter - advance_debt),
      "liability_change_account": vacation_liability_change_account(SalaryAccountContext(employee["employment_type"], employee["personnel_category"])),
    }

  rows = [row_of(employee) for employee in employees]
  summed = ("accrued_amount", "accrued_avgifter", "advance_vacation_debt", "total_liability", "net_liability")
  return {
    "rows": rows,
    "totals": {key: _r(sum(row[key] for row in rows)) for key in summed} | {"computed_liability": 0, "computed_avgifter": 0, "computed_total": 0},
    "as_of_date": as_of,
    "vacation_year_start": year_start,
    "closed_year": {"start": closure["vacation_year_start"], "end": closure["end"]} if closure else None,
    "remeasured_at": anchor["as_of_date"] if anchor else None,
  }


def vacation_liability_check(report: Mapping[str, Any], booked: Mapping[str, float]) -> dict[str, float]:
  """vacationLiabilityCheck: the booked 2920/2940 next to the report. `difference*` is booked less the specification: something
  other than the salary runs and closes moved the account. `computedDifference*` is what a remeasurement would book."""
  totals, booked_2920, booked_2940 = report["totals"], booked["booked2920"], booked["booked2940"]
  return {
    "booked2920": booked_2920,
    "booked2940": booked_2940,
    "difference2920": _r(booked_2920 - totals["accruedAmount"]),
    "difference2940": _r(booked_2940 - totals["accruedAvgifter"]),
    "computedDifference2920": _r(totals["computedLiability"] - booked_2920),
    "computedDifference2940": _r(totals["computedAvgifter"] - booked_2940),
    "computedDifferenceTotal": _r(totals["computedLiability"] + totals["computedAvgifter"] - booked_2920 - booked_2940),
  }
