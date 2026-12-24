"""Rows of the payroll register for the pg tests that write them directly: an employee and a salary run. The
personnummer is an opaque value, unique per company, never decrypted there."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def insert_row(session: AsyncSession, table: str, values: dict[str, Any]) -> None:
  await session.execute(text(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(f':{column}' for column in values)})"), values)


async def insert_employee(session: AsyncSession, company_id: UUID, user_id: UUID, **columns: Any) -> UUID:
  employee_id = uuid4()
  await insert_row(
    session,
    "employees",
    {
      "id": employee_id,
      "company_id": company_id,
      "user_id": user_id,
      "first_name": "Test",
      "last_name": "Testsson",
      "personnummer": f"enc-{employee_id}",
      "personnummer_last4": "0000",
      "employment_start": date(2026, 1, 1),
      **columns,
    },
  )
  return employee_id


async def insert_salary_run(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  *,
  period_month: int = 10,
  payment_date: date = date(2026, 10, 25),
  status: str = "draft",
  **columns: Any,
) -> UUID:
  run_id = uuid4()
  await insert_row(
    session,
    "salary_runs",
    {
      "id": run_id,
      "company_id": company_id,
      "user_id": user_id,
      "period_year": 2026,
      "period_month": period_month,
      "payment_date": payment_date,
      "status": status,
      **columns,
    },
  )
  return run_id


async def insert_run_employee(session: AsyncSession, company_id: UUID, run_id: UUID, employee_id: UUID, **columns: Any) -> UUID:
  """A monthly employee's row (payslip) on the run, 35 000 a month at full time."""
  row_id = uuid4()
  await insert_row(
    session,
    "salary_run_employees",
    {
      "id": row_id,
      "salary_run_id": run_id,
      "employee_id": employee_id,
      "company_id": company_id,
      "salary_type": "monthly",
      "monthly_salary": 35000,
      "employment_degree": 100,
      **columns,
    },
  )
  return row_id
