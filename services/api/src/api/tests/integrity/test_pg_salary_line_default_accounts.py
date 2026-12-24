"""Port of tests/pg/salary-line-default-accounts.pg.test.ts, its personnel_category half
(20261015010100_employees_personnel_category.sql): the category columns default to tjansteman (how every existing row
was booked) and accept only the two categories.

Dropped: the three backfill cases. They replay 20261015010000, which clears default accounts Accounted once cached on
unbooked runs; Fortknox starts fresh (PLAN 1 Data) and has no counterpart. tests/salary/test_account_mapping.py holds
the migration's value list against the resolver."""

from uuid import UUID

import pytest
from api.tests.fixtures.payroll import insert_employee, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _seed(session: AsyncSession) -> tuple[UUID, UUID]:
  s = await seed_company(session)
  employee_id = await insert_employee(session, s.company_id, s.user_id, employment_type="employee")
  run_id = await insert_salary_run(session, s.company_id, s.user_id)
  return employee_id, await insert_run_employee(session, s.company_id, run_id, employee_id)


async def _category(session: AsyncSession, table: str, row_id: UUID) -> str | None:
  return await scalar(session, f"SELECT personnel_category FROM {table} WHERE id = :id", id=row_id)


async def _set_category(session: AsyncSession, table: str, row_id: UUID, category: str | None) -> None:
  await session.execute(text(f"UPDATE {table} SET personnel_category = :category WHERE id = :id"), {"category": category, "id": row_id})


class TestPersonnelCategory:
  async def test_defaults_to_tjansteman_on_employees_and_on_the_roster_stamp(self, session: AsyncSession) -> None:
    employee_id, sre_id = await _seed(session)
    assert await _category(session, "employees", employee_id) == "tjansteman"
    assert await _category(session, "salary_run_employees", sre_id) == "tjansteman"

  async def test_accepts_arbetare_and_refuses_anything_else_on_both_tables(self, session: AsyncSession) -> None:
    employee_id, sre_id = await _seed(session)
    for table, row_id in (("employees", employee_id), ("salary_run_employees", sre_id)):
      await _set_category(session, table, row_id, "arbetare")
      assert await _category(session, table, row_id) == "arbetare"

    async with refused(session) as refusal:
      await _set_category(session, "employees", employee_id, "kollektiv")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "employees_personnel_category_check")
    async with refused(session) as refusal:
      await _set_category(session, "salary_run_employees", sre_id, None)
    assert refusal.sqlstate == "23502"
    async with refused(session) as refusal:
      await _set_category(session, "salary_run_employees", sre_id, "owner")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "salary_run_employees_personnel_category_check")
