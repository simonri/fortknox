"""One employee's open vacation balance, as the v1 GET /employees/{id}/vacation-balance and the MCP tool
gnubok_get_vacation_balance answer it (port of src/lib/salary/vacation-balance.ts).

The employee is read first, so a wrong id is EMPLOYEE_NOT_FOUND, never "no balance yet". A missing ledger row is
VACATION_BALANCE_NOT_FOUND, not zeros: the row is seeded by the first booked run (or the vacation year close), and zeros
would claim no entitlement.

The SEK estimate is the BFNAR 2016:10 day valuation the year close also uses (day_value_sek at the company's
vacation_day_value convention; under procentregeln the earning year's day value where Fortknox holds that year), on
remaining paid days plus sparade dagar still held, floored at zero: an overdrawn balance is a receivable, not a negative
skuld. Computed on the TS's doubles, as the year close is.
"""

from typing import Any, Literal, TypedDict

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.money import round_ore_double
from api.salary.calculation_policy import vacation_day_value_policy_from
from api.salary.procentregeln_liability import load_procentregeln_liability_values
from api.salary.rows import attempt, json_rows, select_rows, sqlstate
from api.salary.semesterberedning import day_value_sek
from api.salary.vacation_category import remaining_saved_days, sum_days
from api.salary.vacation_net_days import paid_days_as_days_off, paid_days_per_day_off

_EMPLOYEE_COLUMNS = (
  "id, vacation_rule, vacation_days_per_year, vacation_pay_rate, semestertillagg_rate, salary_type, monthly_salary, employment_degree, "
  + "hourly_rate, hours_per_week, workdays_per_week, employment_start, employment_end"
)


class VacationBalance(TypedDict):
  employee_vacation_balance_id: str
  employee_id: str
  vacation_year_start: str
  entitled_days: float
  accrued_days: float
  taken_days: float
  remaining_days: float
  # The days the employee can still take off: remaining_days at five workdays a week or more, fewer below (25 paid days
  # are 20 days off at four days a week, Semesterlagen 12 a §; vacation_net_days).
  remaining_days_off: float
  # Origin year -> days still held (the seed minus saved_days_taken).
  saved_days: dict[str, float]
  saved_days_total: float
  # Origin year -> days consumed this year by saved vacation lines.
  saved_days_taken: dict[str, float]
  unpaid_days: float
  advance_days: float
  forced_payout_days: float
  estimated_liability_sek: float


class VacationBalanceRead(TypedDict):
  ok: Literal[True]
  data: VacationBalance


class VacationBalanceFailure(TypedDict):
  ok: Literal[False]
  code: Literal["EMPLOYEE_NOT_FOUND", "VACATION_BALANCE_NOT_FOUND"]


class VacationBalanceError(TypedDict):
  ok: Literal[False]
  code: Literal["INTERNAL_ERROR"]
  cause: Any


type VacationBalanceResult = VacationBalanceRead | VacationBalanceFailure | VacationBalanceError


async def read_vacation_balance(session: AsyncSession, *, company_id: Any, employee_id: str) -> VacationBalanceResult:
  found = await select_rows(session, "employees", {"id": employee_id, "company_id": company_id}, columns=_EMPLOYEE_COLUMNS)
  # A malformed id (22P02) is a wrong id.
  if found.error is not None and sqlstate(found.error) != "22P02":
    return {"ok": False, "code": "INTERNAL_ERROR", "cause": found.error}
  employees = json_rows(found) if found.error is None else []
  if not employees:
    return {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
  employee = employees[0]

  ledger = await attempt(
    session,
    """
      SELECT id, employee_id, vacation_year_start, entitled_days, accrued_days, taken_days, saved_days, forced_payout_days, unpaid_days,
             advance_days, saved_days_taken
      FROM employee_vacation_balances
      WHERE company_id = :c AND employee_id = CAST(CAST(:e AS text) AS uuid) AND status = 'open'
      ORDER BY vacation_year_start DESC
      LIMIT 1
    """,
    {"c": company_id, "e": employee_id},
  )
  if ledger.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "cause": ledger.error}
  balances = json_rows(ledger)
  if not balances:
    return {"ok": False, "code": "VACATION_BALANCE_NOT_FOUND"}
  row = balances[0]

  saved_days = remaining_saved_days(row["saved_days"], row["saved_days_taken"])
  saved_total = sum_days(saved_days)
  remaining = round_ore_double(row["entitled_days"] - row["taken_days"])

  # The company's day-value convention, the one the report and the year close price with. A failed read prices with the
  # default, as upstream.
  policy = await select_rows(session, "company_settings", {"company_id": company_id}, columns="salary_calculation_policy, salary_vacation_year_basis")
  settings = policy.rows[0] if policy.error is None and len(policy.rows) == 1 else {}
  day_value = day_value_sek(employee, vacation_day_value_policy_from(settings.get("salary_calculation_policy")))

  # Procentregeln: a day is worth what the payout pays for it, the earning year's semesterlön per day (16 b §), not
  # today's salary; the estimate stands in where Fortknox lacks that year.
  if employee["vacation_rule"] == "procentregeln" and employee["employment_start"]:
    try:
      values = await load_procentregeln_liability_values(
        session,
        company_id=company_id,
        basis="statutory_apr_mar" if settings.get("salary_vacation_year_basis") == "statutory_apr_mar" else "calendar",
        as_of_date=today_iso_stockholm(),
        employees=[employee],
      )
    except DBAPIError as err:
      return {"ok": False, "code": "INTERNAL_ERROR", "cause": err}
    value = values.get(employee["id"])
    if value is not None and value.per_day is not None:
      day_value = value.per_day

  return {
    "ok": True,
    "data": {
      "employee_vacation_balance_id": row["id"],
      "employee_id": row["employee_id"],
      "vacation_year_start": row["vacation_year_start"],
      "entitled_days": row["entitled_days"],
      "accrued_days": row["accrued_days"],
      "taken_days": row["taken_days"],
      "remaining_days": remaining,
      "remaining_days_off": paid_days_as_days_off(remaining, paid_days_per_day_off(employee["vacation_days_per_year"], employee["workdays_per_week"])),
      "saved_days": saved_days,
      "saved_days_total": saved_total,
      "saved_days_taken": row["saved_days_taken"],
      "unpaid_days": row["unpaid_days"],
      "advance_days": row["advance_days"],
      "forced_payout_days": row["forced_payout_days"],
      "estimated_liability_sek": round_ore_double(max(0, remaining + saved_total) * day_value),
    },
  }
