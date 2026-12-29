"""Owner tax's queries. Ids and dates are text, as the services compare them; amounts are Decimal."""

from collections.abc import Collection
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row, pg_value
from api.models.import_export import EmployeeOpeningBalance
from api.models.platform import K10OwnerInput, OwnerLoan, OwnerLoanInterest
from api.models.salary import Employee, EmployeeFSkattStatus, SalaryRun, SalaryRunEmployee, SalaryRunStatus
from api.models.tenancy import CompanyRole

# Run statuses whose pay counts (YTD_COUNTED_STATUSES of the payroll's year-to-date).
_COUNTED_RUN_STATUSES = (SalaryRunStatus.APPROVED, SalaryRunStatus.PAID, SalaryRunStatus.BOOKED)
_K10_INPUTS = tuple(
  getattr(K10OwnerInput, name)
  for name in "party_id saved_dividend_space cost_basis_override payroll_base_override own_pay_override uses_basic_amount note updated_at".split()
)

_LOAN = tuple(
  getattr(OwnerLoan, name)
  for name in (
    "id party_id kind direction relation related_to_party_id relation_detail account principal outstanding interest_rate start_date "
    + "maturity_date terms document_id exception exception_note status repaid_on note created_at"
  ).split()
)
_INTEREST = tuple(getattr(OwnerLoanInterest, name) for name in "owner_loan_id income_year interest_amount tax_withheld note".split())


def _row(mapping: Any) -> dict[str, Any]:
  return {key: value if isinstance(value, Decimal) else pg_value(value) for key, value in dict(mapping).items()}


async def k10_inputs(session: AsyncSession, company_id: UUID, income_year: int) -> dict[str, dict[str, Any]]:
  """What each owner entered for the year, by party."""
  statement = select(*_K10_INPUTS).where(K10OwnerInput.company_id == company_id, K10OwnerInput.income_year == income_year)
  rows = [_row(row) for row in (await session.execute(statement)).mappings()]
  return {row.pop("party_id"): row for row in rows}


async def upsert_k10_inputs(session: AsyncSession, company_id: UUID, party_id: str, income_year: int, **values: Any) -> None:
  statement = pg_insert(K10OwnerInput).values(company_id=company_id, party_id=UUID(party_id), income_year=income_year, **values)
  await session.execute(statement.on_conflict_do_update(index_elements=["company_id", "party_id", "income_year"], set_=values))


async def role_periods(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """{party_id, role, valid_from, valid_to} of every role the company has had."""
  r = CompanyRole
  statement = select(r.party_id, r.role, r.valid_from, r.valid_to).where(r.company_id == company_id)
  return [pg_row(row) for row in (await session.execute(statement)).mappings()]


async def paid_salary_runs(session: AsyncSession, company_id: UUID, year: int) -> list[UUID]:
  """The runs whose pay is authorised, with their betalningsdag in the year."""
  run = SalaryRun
  statement = select(run.id).where(
    run.company_id == company_id, run.status.in_(_COUNTED_RUN_STATUSES), run.payment_date.between(date(year, 1, 1), date(year, 12, 31))
  )
  return list(await session.scalars(statement))


async def gross_pay(session: AsyncSession, company_id: UUID, run_ids: Collection[UUID]) -> list[tuple[str, Decimal]]:
  """(employee, kontant bruttolön) per payslip of the runs, but those taken out of the AGI."""
  slip = SalaryRunEmployee
  statement = (
    select(slip.employee_id, slip.gross_salary)
    .where(slip.company_id == company_id, slip.salary_run_id.in_(run_ids), slip.removed_from_agi.is_not(True))
    .order_by(slip.id)
  )
  return [(str(employee_id), gross) for employee_id, gross in await session.execute(statement)]


async def opening_gross(session: AsyncSession, company_id: UUID, year: int) -> list[tuple[str, Decimal]]:
  """(employee, year-to-date gross) of the cutover opening balances dated in the year."""
  opening = EmployeeOpeningBalance
  statement = (
    select(opening.employee_id, opening.ytd_gross)
    .where(opening.company_id == company_id, opening.cutover_date.between(date(year, 1, 1), date(year, 12, 31)), opening.ytd_gross > 0)
    .order_by(opening.id)
  )
  return [(str(employee_id), gross) for employee_id, gross in await session.execute(statement)]


async def employees(session: AsyncSession, company_id: UUID, employee_ids: Collection[str]) -> dict[str, tuple[str, str, bool]]:
  """(first name, last name, whether approved for F-skatt) by employee."""
  e = Employee
  statement = select(e.id, e.first_name, e.last_name, e.f_skatt_status).where(e.company_id == company_id, e.id.in_([UUID(id_) for id_ in employee_ids]))
  return {str(row.id): (row.first_name, row.last_name, row.f_skatt_status == EmployeeFSkattStatus.F_SKATT) for row in await session.execute(statement)}


async def owner_loans(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every loan and security of the register, the latest first."""
  statement = select(*_LOAN).where(OwnerLoan.company_id == company_id).order_by(OwnerLoan.start_date.desc())
  return [_row(row) for row in (await session.execute(statement)).mappings()]


async def owner_loan(session: AsyncSession, company_id: UUID, loan_id: str) -> dict[str, Any] | None:
  statement = select(*_LOAN).where(OwnerLoan.company_id == company_id, OwnerLoan.id == UUID(loan_id))
  row = (await session.execute(statement)).mappings().one_or_none()
  return _row(row) if row is not None else None


async def insert_owner_loan(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  statement = insert(OwnerLoan).values(company_id=company_id, **values).returning(OwnerLoan.id)
  return str((await session.execute(statement)).scalar_one())


async def update_owner_loan(session: AsyncSession, company_id: UUID, loan_id: str, **values: Any) -> None:
  await session.execute(update(OwnerLoan).where(OwnerLoan.company_id == company_id, OwnerLoan.id == UUID(loan_id)).values(**values))


async def loan_interest(session: AsyncSession, company_id: UUID, income_year: int | None = None) -> list[dict[str, Any]]:
  """The interest per loan and inkomstår, of one year or of all, the latest first."""
  statement = select(*_INTEREST).where(OwnerLoanInterest.company_id == company_id)
  if income_year is not None:
    statement = statement.where(OwnerLoanInterest.income_year == income_year)
  return [_row(row) for row in (await session.execute(statement.order_by(OwnerLoanInterest.income_year.desc()))).mappings()]


async def upsert_loan_interest(session: AsyncSession, company_id: UUID, loan_id: str, income_year: int, **values: Any) -> None:
  statement = pg_insert(OwnerLoanInterest).values(company_id=company_id, owner_loan_id=UUID(loan_id), income_year=income_year, **values)
  await session.execute(statement.on_conflict_do_update(index_elements=["owner_loan_id", "income_year"], set_=values))
