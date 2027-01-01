"""Whether the company has employees, from the columns that say so (port of src/lib/agent/composer/employee-facts.ts).

Strongest evidence first:
1. Active `employees` rows. A positive count is a hard fact; zero is not the opposite one, since a company that has not opened
   the payroll module also has none.
2. Bolagsverket's registered interval ("5-9") in `companies.tic_snapshot`, only as fresh as the last TIC fetch.
3. `company_settings.employer_registered`: nullable, so a value is attested and settles the question in both directions.
4. `company_settings.pays_salaries`: true is evidence, false is the column's default and says nothing.

A registered employer may have nobody on payroll, so a number is only ever reported when employee rows back it.
"""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.reconciliation import db


@dataclass(frozen=True, slots=True)
class EmployeeFacts:
  # Employees flagged active; None when the count could not be read.
  active_employees: int | None = None
  tic_employee_range: str | None = None
  # None: never attested.
  employer_registered: bool | None = None
  pays_salaries: bool | None = None


@dataclass(frozen=True, slots=True)
class EmployeeCount:
  count: int
  kind: Literal["count"] = "count"


@dataclass(frozen=True, slots=True)
class EmployeeRange:
  range: str
  kind: Literal["range"] = "range"


@dataclass(frozen=True, slots=True)
class EmployerFact:
  is_employer: bool
  kind: Literal["employer"] = "employer"


@dataclass(frozen=True, slots=True)
class EmployeesUnknown:
  kind: Literal["unknown"] = "unknown"


type EmployeeVerdict = EmployeeCount | EmployeeRange | EmployerFact | EmployeesUnknown


async def load_active_employee_count(session: AsyncSession, company_id: UUID | str) -> int | None:
  """loadActiveEmployeeCount: None (not 0) on an error, so "we could not read this" never reads as "nobody"."""
  row = await db.guarded(
    session, lambda: db.one(session, "SELECT count(*) AS n FROM employees WHERE company_id = :c AND is_active = true", {"c": company_id}), None
  )
  return row["n"] if row else None


def resolve_employee_facts(facts: EmployeeFacts) -> EmployeeVerdict:
  """resolveEmployeeFacts: the strongest fact available, or that there is none."""
  if facts.active_employees is not None and facts.active_employees > 0:
    return EmployeeCount(facts.active_employees)
  interval = js_trim(facts.tic_employee_range or "")
  if interval:
    return EmployeeRange(interval)
  if facts.employer_registered is True or facts.pays_salaries is True:
    return EmployerFact(is_employer=True)
  if facts.employer_registered is False:
    return EmployerFact(is_employer=False)
  return EmployeesUnknown()
