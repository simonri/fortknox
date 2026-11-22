"""Ports of src/lib/salary/__tests__/salary-absence-days.pg.test.ts (3 cases) and salary-worked-days.pg.test.ts
(8 cases): tenant isolation, the natural-key unique indexes, and the 24h cap across worked and absence hours on one
date (check_salary_day_hours_cap, kept SQL).

- Tenant reads were RLS; they are the CompanyScoped hook (api.companies.scoping.company_scope), as in
  test_pg_company_inbound_domains.py. Fortknox has no RLS (PLAN 4.1 step 4).
- The cross-tenant insert was the tables' WITH CHECK policy; the aa_enforce_company_writer_role trigger refuses it the
  same way ('row-level security: no write access ...', 42501) for a caller running as an end user (as_user).
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.salary import SalaryAbsenceDay, SalaryWorkedDay
from api.tests.fixtures.pg import Seeded, as_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_employee(session: AsyncSession, seeded: Seeded, *, hourly: bool = False) -> UUID:
  employee_id = uuid4()
  pay = "hourly_rate, salary_type" if hourly else "monthly_salary, salary_type"
  await session.execute(
    text(f"""
      INSERT INTO employees (id, user_id, company_id, first_name, last_name, personnummer, personnummer_last4, employment_start, {pay}, tax_table_number)
      VALUES (:id, :u, :c, 'Test', 'Person', '199001011234', '1234', '2026-01-01', :pay, :type, 32)
    """),
    {"id": employee_id, "u": seeded.user_id, "c": seeded.company_id, "pay": 250 if hourly else 30000, "type": "hourly" if hourly else "monthly"},
  )
  return employee_id


async def _absence_day(session: AsyncSession, company_id: UUID, employee_id: UUID, day: str, hours: float = 8, absence_type: str = "sick") -> UUID:
  row_id = uuid4()
  await session.execute(
    text("INSERT INTO salary_absence_days (id, company_id, employee_id, absence_date, absence_type, hours) VALUES (:id, :c, :e, :d, :t, :h)"),
    {"id": row_id, "c": company_id, "e": employee_id, "d": date.fromisoformat(day), "t": absence_type, "h": hours},
  )
  return row_id


async def _worked_day(session: AsyncSession, company_id: UUID, employee_id: UUID, day: str, hours: float = 8) -> UUID:
  row_id = uuid4()
  await session.execute(
    text("INSERT INTO salary_worked_days (id, company_id, employee_id, work_date, hours) VALUES (:id, :c, :e, :d, :h)"),
    {"id": row_id, "c": company_id, "e": employee_id, "d": date.fromisoformat(day), "h": hours},
  )
  return row_id


class TestSalaryAbsenceDays:
  async def test_a_user_only_sees_absence_days_for_their_own_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await _absence_day(session, a.company_id, await _insert_employee(session, a), "2026-04-15")
    await _absence_day(session, b.company_id, await _insert_employee(session, b), "2026-04-16")
    async with company_scope(session, a.user_id, a.company_id):
      rows = (await session.execute(select(SalaryAbsenceDay.company_id))).scalars().all()
    assert list(rows) == [a.company_id]

  async def test_blocks_insert_into_another_tenant(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    emp_b = await _insert_employee(session, b)
    async with as_user(session, a.user_id, a.company_id), refused(session, "(?i)row-level security"):
      await _absence_day(session, b.company_id, emp_b, "2026-04-17")

  async def test_enforces_unique_employee_date_type(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    emp = await _insert_employee(session, a)
    await _absence_day(session, a.company_id, emp, "2026-04-15")
    async with refused(session, "(?i)duplicate key|unique"):
      await _absence_day(session, a.company_id, emp, "2026-04-15")


class TestSalaryWorkedDaysTenancy:
  async def test_a_user_only_sees_worked_days_for_their_own_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await _worked_day(session, a.company_id, await _insert_employee(session, a, hourly=True), "2026-04-15")
    await _worked_day(session, b.company_id, await _insert_employee(session, b, hourly=True), "2026-04-16")
    async with company_scope(session, a.user_id, a.company_id):
      rows = (await session.execute(select(SalaryWorkedDay.company_id))).scalars().all()
    assert list(rows) == [a.company_id]

  async def test_blocks_insert_into_another_tenant(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    emp_b = await _insert_employee(session, b, hourly=True)
    async with as_user(session, a.user_id, a.company_id), refused(session, "(?i)row-level security"):
      await _worked_day(session, b.company_id, emp_b, "2026-04-17")

  async def test_enforces_unique_employee_work_date(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    emp = await _insert_employee(session, a, hourly=True)
    await _worked_day(session, a.company_id, emp, "2026-04-15")
    async with refused(session, "(?i)duplicate key|unique"):
      await _worked_day(session, a.company_id, emp, "2026-04-15")


class TestTwentyFourHourCap:
  async def test_allows_half_day_mixing(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    emp = await _insert_employee(session, a, hourly=True)
    await _worked_day(session, a.company_id, emp, "2026-04-20", 4)
    await _absence_day(session, a.company_id, emp, "2026-04-20", 4)

  async def test_allows_up_to_exactly_24h_combined(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    emp = await _insert_employee(session, a, hourly=True)
    await _worked_day(session, a.company_id, emp, "2026-04-21", 16)
    await _absence_day(session, a.company_id, emp, "2026-04-21", 8)

  async def test_blocks_a_worked_day_that_pushes_the_total_above_24h(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    emp = await _insert_employee(session, a, hourly=True)
    await _absence_day(session, a.company_id, emp, "2026-04-22", 20)
    async with refused(session, "(?i)Total tid.*24 timmar"):
      await _worked_day(session, a.company_id, emp, "2026-04-22", 6)

  async def test_blocks_an_absence_day_that_pushes_the_total_above_24h(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    emp = await _insert_employee(session, a, hourly=True)
    await _worked_day(session, a.company_id, emp, "2026-04-23", 20)
    async with refused(session, "(?i)Total tid.*24 timmar"):
      await _absence_day(session, a.company_id, emp, "2026-04-23", 6)

  async def test_an_update_excludes_the_rows_own_previous_contribution(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    emp = await _insert_employee(session, a, hourly=True)
    worked = await _worked_day(session, a.company_id, emp, "2026-04-24", 8)
    await _absence_day(session, a.company_id, emp, "2026-04-24", 8)
    await session.execute(text("UPDATE salary_worked_days SET hours = 6 WHERE id = :id"), {"id": worked})
