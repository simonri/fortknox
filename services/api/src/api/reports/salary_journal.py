"""Lönejournal: the per-employee salary register, underlag for the AGI reconciliation and part of the systemdokumentation per
BFNAR 2013:2 (port of src/lib/reports/salary-journal.ts). On doubles, as the salary module's figures are."""

import math
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.money import round_ore_double, to_double
from api.parties.collation import en_key
from api.salary.effective_figures import effective_row

SALARY_JOURNAL_GROUPS = ("arbetare", "tjansteman", "company_owner", "board_member")
"""The groups the journal totals by: the two personnel categories (Fora reads arbetare, Collectum tjänstemän), then owners and
board members, who book on their own accounts."""

_TOTALS = ("grossSalary", "taxWithheld", "netSalary", "avgifterAmount", "vacationAccrual", "vacationAccrualAvgifter", "totalEmployerCost")
# Runs whose verifikat is posted: their category is the booking's stamp.
_BOOKED_RUN_STATUSES = ("booked", "corrected")

_BOOKED_ROWS = text("""
  SELECT sre.*, r.period_year AS run_year, r.period_month AS run_month, r.payment_date::text AS run_payment_date, r.status AS run_status,
         e.id AS emp_id, e.first_name, e.last_name, e.personnummer_last4, e.employment_type AS emp_employment_type,
         e.personnel_category AS emp_personnel_category, e.f_skatt_status AS emp_f_skatt_status
  FROM salary_run_employees sre
  JOIN salary_runs r ON r.id = sre.salary_run_id
  LEFT JOIN employees e ON e.id = sre.employee_id
  WHERE sre.company_id = CAST(:c AS uuid) AND r.period_year = :year AND r.status = 'booked'
  ORDER BY sre.created_at, sre.id
""")


async def generate_salary_journal(
  session: AsyncSession, company_id: UUID | str, year: int, month_from: float | None = None, month_to: float | None = None
) -> dict[str, Any]:
  """generateSalaryJournal: {rows, totals, groupTotals, period {year, monthFrom?, monthTo?}} of the year's booked runs, by month
  and name. A month that is NaN limits nothing and is null in the period."""
  rows = []
  for found in (await session.execute(_BOOKED_ROWS, {"c": str(company_id), "year": year})).mappings():
    if (month_from and found["run_month"] < month_from) or (month_to and found["run_month"] > month_to):
      continue
    run = {key: found[f"run_{column}"] for key, column in _RUN_COLUMNS}
    employee = None
    if found["emp_id"] is not None:
      employee = {
        **{key: found[key] for key in ("first_name", "last_name", "personnummer_last4")},
        **{key: found[f"emp_{key}"] for key in ("employment_type", "personnel_category", "f_skatt_status")},
      }
    rows.append(to_salary_journal_row({**found, "employee_id": str(found["employee_id"]), "employee": employee}, run))
  name_key = await en_key({r["employeeName"] for r in rows}, session)
  rows.sort(key=lambda r: (r["periodMonth"], name_key(r["employeeName"])))
  months = {key: None if math.isnan(month) else month for key, month in (("monthFrom", month_from), ("monthTo", month_to)) if month is not None}
  return {"rows": rows, "totals": salary_journal_totals(rows), "groupTotals": salary_journal_group_totals(rows), "period": {"year": year, **months}}


_RUN_COLUMNS = (("period_year", "year"), ("period_month", "month"), ("payment_date", "payment_date"), ("status", "status"))


def to_salary_journal_row(sre: Mapping[str, Any], run: Mapping[str, Any]) -> dict[str, Any]:
  """toSalaryJournalRow: one salary_run_employees row (with its `employee` embed: first_name, last_name, personnummer_last4,
  employment_type, personnel_category, f_skatt_status) as a lönejournal row. The per-run bokföringsunderlag reads the same
  mapping, so the two cannot disagree on what a figure means.

  Tax, net, avgifter and employer cost are the effective figures (review-step overrides applied), which the AGI and the posted
  verifikat use. A booked run shows the category its verifikat was posted with, an unbooked one the employee's; owners and board
  members have none."""
  employee = sre.get("employee")
  effective = effective_row(sre)
  employment_type = (employee or {}).get("employment_type") or "employee"
  category = sre.get("personnel_category") if run["status"] in _BOOKED_RUN_STATUSES else (employee or {}).get("personnel_category")
  return {
    "employeeId": sre["employee_id"],
    "employeeName": f"{employee['first_name']} {employee['last_name']}" if employee else "Okänd",
    "personnummerLast4": (employee or {}).get("personnummer_last4") or "????",
    "employmentType": employment_type,
    "personnelCategory": (category or "tjansteman") if employment_type == "employee" else None,
    "periodYear": run["period_year"],
    "periodMonth": run["period_month"],
    "paymentDate": run["payment_date"],
    "grossSalary": _number(sre["gross_salary"]),
    "taxWithheld": effective.tax_withheld,
    "netSalary": effective.net_salary,
    "avgifterAmount": effective.avgifter_amount,
    "avgifterRate": _number(sre["avgifter_rate"]),
    "vacationAccrual": _number(sre["vacation_accrual"]),
    "vacationAccrualAvgifter": _number(sre["vacation_accrual_avgifter"]),
    "totalEmployerCost": effective.employer_cost,
    "sickDays": _number(sre["sick_days"]),
    "vabDays": _number(sre["vab_days"]),
    "parentalDays": _number(sre["parental_days"]),
    "vacationDaysTaken": _number(sre["vacation_days_taken"]),
    "salaryRunStatus": run["status"],
  }


def _number(value: Any) -> Any:
  return None if value is None else to_double(value)


def salary_journal_group(row: Mapping[str, Any]) -> str:
  """salaryJournalGroup: owners and board members first, then the category."""
  if row["employmentType"] in ("company_owner", "board_member"):
    return row["employmentType"]
  return row["personnelCategory"] or "tjansteman"


def salary_journal_group_totals(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """salaryJournalGroupTotals: {group, employeeCount (distinct employees), ...totals} for the groups that have rows."""
  grouped = ((group, [row for row in rows if salary_journal_group(row) == group]) for group in SALARY_JOURNAL_GROUPS)
  return [{"group": group, "employeeCount": len({r["employeeId"] for r in of}), **salary_journal_totals(of)} for group, of in grouped if of]


def salary_journal_totals(rows: Sequence[Mapping[str, Any]]) -> dict[str, float]:
  """salaryJournalTotals: the column totals, rounded to öre."""
  totals = dict.fromkeys(_TOTALS, 0.0)
  for row in rows:
    for key in _TOTALS:
      totals[key] += row[key] or 0.0
  return {key: round_ore_double(total) for key, total in totals.items()}
