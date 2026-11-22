"""Port of src/lib/salary/__tests__/ef-no-owner-employee.pg.test.ts (8 cases): the enforce_ef_no_owner_employee trigger
(kept SQL). An enskild firma may employ staff but never put its owner or board on payroll (owner compensation is
egna uttag, not lön); ordinary employees stay allowed for every entity type. The inserts bypass tenancy, as
Accounted's superuser pool did: this exercises the trigger."""

from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_company, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OWNER_REFUSED = "(?i)kan inte ha sin ägare"


async def _company(session: AsyncSession, entity_type: str) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  return user_id, await insert_company(session, user_id, entity_type=entity_type)


async def _insert_employee(session: AsyncSession, user_id: UUID, company_id: UUID, employment_type: str) -> UUID:
  employee_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employees (id, user_id, company_id, first_name, last_name, personnummer, personnummer_last4, employment_start,
                             employment_type, monthly_salary, tax_table_number)
      VALUES (:id, :u, :c, 'Test', 'Person', '199001011234', '1234', '2026-01-01', :t, 30000, 32)
    """),
    {"id": employee_id, "u": user_id, "c": company_id, "t": employment_type},
  )
  return employee_id


class TestInsert:
  async def test_rejects_company_owner_for_an_enskild_firma(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session, "enskild_firma")
    async with refused(session, OWNER_REFUSED):
      await _insert_employee(session, user_id, company_id, "company_owner")

  async def test_rejects_board_member_for_an_enskild_firma(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session, "enskild_firma")
    async with refused(session, OWNER_REFUSED):
      await _insert_employee(session, user_id, company_id, "board_member")

  async def test_allows_ordinary_employees_for_an_enskild_firma(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session, "enskild_firma")
    await _insert_employee(session, user_id, company_id, "employee")

  async def test_allows_company_owner_for_an_aktiebolag(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session, "aktiebolag")
    await _insert_employee(session, user_id, company_id, "company_owner")

  async def test_uses_company_settings_entity_type_over_companies(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session, "aktiebolag")
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id, entity_type) VALUES (:u, :c, 'enskild_firma')"), {"u": user_id, "c": company_id}
    )
    async with refused(session, OWNER_REFUSED):
      await _insert_employee(session, user_id, company_id, "company_owner")


class TestUpdate:
  async def test_rejects_changing_an_ef_employee_to_company_owner(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session, "enskild_firma")
    employee_id = await _insert_employee(session, user_id, company_id, "employee")
    async with refused(session, OWNER_REFUSED):
      await session.execute(text("UPDATE employees SET employment_type = 'company_owner' WHERE id = :id"), {"id": employee_id})

  async def test_allows_unrelated_edits_to_an_ef_employee(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session, "enskild_firma")
    employee_id = await _insert_employee(session, user_id, company_id, "employee")
    await session.execute(text("UPDATE employees SET monthly_salary = 42000 WHERE id = :id"), {"id": employee_id})

  async def test_allows_changing_an_aktiebolag_employee_to_company_owner(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session, "aktiebolag")
    employee_id = await _insert_employee(session, user_id, company_id, "employee")
    await session.execute(text("UPDATE employees SET employment_type = 'company_owner' WHERE id = :id"), {"id": employee_id})
