"""Port of src/lib/salary/__tests__/opening-balances-lock.test.ts (1 case). PostgREST's 1,000-row page does not exist
here; the case holds that a lock is found however many booked payslips come before it."""

from uuid import UUID

import pytest
from api.models.user import User
from api.salary.opening_balances import get_locking_runs
from api.tests.salary.conftest import insert_employee, insert_run
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
async def test_locks_an_employee_whose_booked_payslip_sits_past_the_first_1000_rows(session: AsyncSession, user: User, company: UUID) -> None:
  first = await insert_employee(session, company, user.id)
  second = await insert_employee(session, company, user.id, personnummer="190101010008")
  run = await insert_run(session, company, user.id, status="booked")
  await session.execute(
    text(
      "INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status, voucher_series) "
      + "SELECT gen_random_uuid(), company_id, user_id, 2100 + n / 12, n % 12 + 1, payment_date, status, voucher_series "
      + "FROM salary_runs, generate_series(1, 1000) AS n WHERE id = :r"
    ),
    {"r": run},
  )
  rows = (
    "INSERT INTO salary_run_employees (id, salary_run_id, employee_id, company_id, employment_degree, monthly_salary, salary_type) "
    + "SELECT {id}, r.id, :e, r.company_id, 100, 30000, 'monthly' FROM salary_runs r WHERE r.company_id = :c AND {where}"
  )
  await session.execute(text(rows.format(id="gen_random_uuid()", where="r.id <> :r")), {"e": first, "c": company, "r": run})
  await session.execute(text(rows.format(id="'ffffffff-ffff-4fff-bfff-ffffffffffff'", where="r.id = :r")), {"e": second, "c": company, "r": run})

  result = await get_locking_runs(session, company, [str(first), str(second)])
  assert result["ok"] is True
  assert result["data"][str(second)] == str(run)
  assert set(result["data"]) == {str(first), str(second)}
