"""Port of tests/pg/employee-vacation-balances.pg.test.ts (20260713122000_vacation_ledger, 7 cases): the vacation
balance ledger and the vacation year closures, and company_settings.salary_vacation_year_basis.

- run: the two UNIQUE constraints, the day-count and saved_days CHECKs, and the vacation year basis default and CHECK.
- run (tenancy gate): 'is isolated per company via RLS' reads through the CompanyScoped hook
  (api.companies.scoping.company_scope), as test_pg_company_inbound_domains.py.
- dropped (RLS, PLAN 4.1 step 4): 'table exists with RLS enabled and all four policies' and 'has SELECT/INSERT/UPDATE
  policies but deliberately NO DELETE policy' assert relrowsecurity and pg_policies. Fortknox has neither; no route
  deletes a vacation_year_closures row.
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.salary import EmployeeVacationBalance
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _seed_employee(session: AsyncSession) -> tuple[Seeded, UUID]:
  seeded = await seed_company(session)
  employee_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
      VALUES (:id, :c, :u, 'Test', 'Testsson', 'enc-payload', '0000', '2026-01-01')
    """),
    {"id": employee_id, "c": seeded.company_id, "u": seeded.user_id},
  )
  return seeded, employee_id


async def _insert_balance(session: AsyncSession, seeded: Seeded, employee_id: UUID, year_start: str = "2026-01-01") -> UUID:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employee_vacation_balances (id, company_id, employee_id, vacation_year_start, entitled_days, taken_days, saved_days)
      VALUES (:id, :c, :e, :y, 25, 3, '{"2025": 5}')
    """),
    {"id": row_id, "c": seeded.company_id, "e": employee_id, "y": date.fromisoformat(year_start)},
  )
  return row_id


class TestEmployeeVacationBalancesSchema:
  async def test_enforces_one_row_per_company_employee_vacation_year(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    await _insert_balance(session, seeded, employee_id)
    async with refused(session) as refusal:
      await _insert_balance(session, seeded, employee_id)
    assert refusal.sqlstate == "23505"
    await _insert_balance(session, seeded, employee_id, "2027-01-01")

  async def test_rejects_negative_day_counts_and_non_object_saved_days(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    async with refused(session) as negative:
      await session.execute(
        text("""
          INSERT INTO employee_vacation_balances (id, company_id, employee_id, vacation_year_start, entitled_days)
          VALUES (:id, :c, :e, '2026-01-01', -1)
        """),
        {"id": uuid4(), "c": seeded.company_id, "e": employee_id},
      )
    assert negative.sqlstate == "23514"
    async with refused(session) as array:
      await session.execute(
        text("""
          INSERT INTO employee_vacation_balances (id, company_id, employee_id, vacation_year_start, saved_days)
          VALUES (:id, :c, :e, '2026-01-01', '[]')
        """),
        {"id": uuid4(), "c": seeded.company_id, "e": employee_id},
      )
    assert array.sqlstate == "23514"

  async def test_is_isolated_per_company(self, session: AsyncSession) -> None:
    seeded, employee_id = await _seed_employee(session)
    await _insert_balance(session, seeded, employee_id)
    outsider = await seed_company(session)

    query = select(EmployeeVacationBalance.id).where(EmployeeVacationBalance.company_id == seeded.company_id)
    async with company_scope(session, seeded.user_id, seeded.company_id):
      assert len((await session.execute(query)).all()) == 1
    async with company_scope(session, outsider.user_id, outsider.company_id):
      assert len((await session.execute(query)).all()) == 0


class TestVacationYearClosuresSchema:
  async def test_enforces_one_closure_per_company_vacation_year_the_replay_anchor(self, session: AsyncSession) -> None:
    seeded, _ = await _seed_employee(session)
    insert = text("""
      INSERT INTO vacation_year_closures (id, company_id, vacation_year_start, closed_by, report)
      VALUES (:id, :c, '2026-01-01', :u, '{"rows": []}')
    """)
    await session.execute(insert, {"id": uuid4(), "c": seeded.company_id, "u": seeded.user_id})
    async with refused(session) as refusal:
      await session.execute(insert, {"id": uuid4(), "c": seeded.company_id, "u": seeded.user_id})
    assert refusal.sqlstate == "23505"


class TestSalaryVacationYearBasis:
  @behind_pin("files", "tests/pg/employee-vacation-balances.pg.test.ts", "company_settings.salary_vacation_year_basis defaults to statutory_apr_mar at the pin")
  async def test_defaults_to_calendar_and_rejects_unknown_values(self, session: AsyncSession) -> None:
    seeded, _ = await _seed_employee(session)
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id) VALUES (:c, :u) ON CONFLICT (company_id) DO NOTHING"),
      {"c": seeded.company_id, "u": seeded.user_id},
    )
    basis = "SELECT salary_vacation_year_basis FROM company_settings WHERE company_id = :c"
    assert await scalar(session, basis, c=seeded.company_id) == "calendar"

    async with refused(session) as refusal:
      await session.execute(text("UPDATE company_settings SET salary_vacation_year_basis = 'anniversary' WHERE company_id = :c"), {"c": seeded.company_id})
    assert refusal.sqlstate == "23514"

    await session.execute(text("UPDATE company_settings SET salary_vacation_year_basis = 'statutory_apr_mar' WHERE company_id = :c"), {"c": seeded.company_id})
    assert await scalar(session, basis, c=seeded.company_id) == "statutory_apr_mar"
