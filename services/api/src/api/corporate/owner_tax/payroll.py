"""The löneunderlag for K10 from the payroll in Fortknox (port of src/lib/bolaget/owner-tax/payroll.ts): the kontant bruttolön paid in a
calendar year (IL 57:17 as amended: cash pay to the employees the year before the inkomstår; benefits and expense reimbursements are not
cash pay).

Per payslip the figure is salary_run_employees.gross_salary, the same figure the AGI declares as kontant ersättning (FK011). A run counts
when its pay is authorised (approved, paid or booked, as the payslip's year-to-date) and its betalningsdag is in the year; a corrected run
is replaced by its correction. Left out: payees with F-skatt (not employees) and payslips taken out of the AGI. A cutover opening balance
(pay from an earlier program) dated in the year adds its year-to-date gross.

Read straight from the payroll tables: owner tax does not depend on the payroll module, it only reads what it booked."""

import unicodedata
from decimal import Decimal
from typing import TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.corporate.owner_tax import repository
from api.money import round_ore, sum_ore
from api.parties.collation import sv_key

_WHITESPACE = js_re(r"\s+")


class PayrollEmployeePay(TypedDict):
  employee_id: str
  name: str
  amount: Decimal


class PayrollYear(TypedDict):
  year: int
  total: Decimal
  runs: int
  # Year-to-date gross from cutover opening balances dated in the year.
  opening_balance_amount: Decimal
  employees: list[PayrollEmployeePay]


async def load_payroll_cash_pay(session: AsyncSession, company_id: UUID, year: int) -> PayrollYear:
  runs = await repository.paid_salary_runs(session, company_id, year)
  slips = await repository.gross_pay(session, company_id, runs) if runs else []
  opening = await repository.opening_gross(session, company_id, year)
  by_employee: dict[str, Decimal] = {}
  for employee_id, gross in [*slips, *opening]:
    by_employee[employee_id] = round_ore(by_employee.get(employee_id, Decimal(0)) + gross)

  people = await repository.employees(session, company_id, by_employee) if by_employee else {}
  employees: list[PayrollEmployeePay] = []
  for employee_id, amount in by_employee.items():
    first_name, last_name, f_skatt = people.get(employee_id, ("", "", False))
    # A payee with F-skatt is no employee: the pay is not löneunderlag.
    if not f_skatt and amount > 0:
      employees.append({"employee_id": employee_id, "name": js_trim(f"{first_name} {last_name}"), "amount": amount})
  name_order = await sv_key((e["name"] for e in employees), session)
  employees.sort(key=lambda e: (-e["amount"], name_order(e["name"])))
  return {
    "year": year,
    "total": sum_ore(e["amount"] for e in employees),
    "runs": len(runs),
    "opening_balance_amount": sum_ore(gross for _, gross in opening),
    "employees": employees,
  }


def name_key(name: str) -> str:
  """Case- and space-insensitive name key for matching an employee to a register person."""
  return js_trim(_WHITESPACE.sub(" ", unicodedata.normalize("NFC", name).lower()))


def own_pay_from_payroll(payroll: PayrollYear, person_name: str) -> tuple[Decimal, list[PayrollEmployeePay]]:
  """The payroll pay of the employees whose name is the person's: the owner's own cash pay, and who they are."""
  key = name_key(person_name)
  matched = [e for e in payroll["employees"] if name_key(e["name"]) == key] if key else []
  return sum_ore(e["amount"] for e in matched), matched
