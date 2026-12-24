"""Port of tests/pg/employees-fora-markup-check.pg.test.ts (20261022201639_employees_fora_markup.sql, the Fora FOK code
an employee is reported to Fora under).

Every door refuses these first (api.salary.fora_markup); the constraints are the backstop for a direct write: the code is
'FOK' plus six digits, the code and its start date are set together or not at all, and only an employment_type
'employee' has one, on INSERT and when an UPDATE turns a coded employee into an owner."""

from datetime import date
from uuid import UUID

import pytest
from api.tests.fixtures.payroll import insert_employee
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

START = date(2024, 1, 1)
EMPLOYEE_ONLY = "employees_fora_markup_employee_only_check"


async def _insert(session: AsyncSession, seeded: Seeded, fok_id: str | None, start_date: date | None, employment_type: str = "employee") -> UUID:
  return await insert_employee(session, seeded.company_id, seeded.user_id, employment_type=employment_type, fora_fok_id=fok_id, fora_fok_start_date=start_date)


class TestEmployeesForaMarkup:
  async def test_accepts_a_code_with_its_start_date_and_no_code_at_all(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    coded = await _insert(session, seeded, "FOK306834", START)
    plain = await _insert(session, seeded, None, None)
    rows = await session.execute(text("SELECT id, fora_fok_id, fora_fok_start_date FROM employees WHERE id = ANY(:ids)"), {"ids": [coded, plain]})
    assert {row[0]: (row[1], row[2]) for row in rows} == {coded: ("FOK306834", START), plain: (None, None)}

  @pytest.mark.parametrize("fok_id", ["FOK12345", "FOK1234567", "fok306834", "306834", "FOK30683A", " FOK306834"])
  async def test_rejects_the_code(self, session: AsyncSession, fok_id: str) -> None:
    seeded = await seed_company(session)
    async with refused(session) as refusal:
      await _insert(session, seeded, fok_id, START)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "employees_fora_fok_id_format_check")

  async def test_rejects_a_code_without_a_start_date_and_a_start_date_without_a_code(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for fok_id, start_date in (("FOK306834", None), (None, START)):
      async with refused(session) as refusal:
        await _insert(session, seeded, fok_id, start_date)
      assert (refusal.sqlstate, refusal.constraint) == ("23514", "employees_fora_markup_complete_check")

  @pytest.mark.parametrize("employment_type", ["company_owner", "board_member"])
  async def test_rejects_a_code_on_an_owner_or_board_member(self, session: AsyncSession, employment_type: str) -> None:
    seeded = await seed_company(session)
    async with refused(session) as refusal:
      await _insert(session, seeded, "FOK306834", START, employment_type)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", EMPLOYEE_ONLY)

  async def test_rejects_turning_a_coded_employee_into_an_owner_and_accepts_it_with_the_code_cleared(self, session: AsyncSession) -> None:
    employee_id = await _insert(session, await seed_company(session), "FOK306834", START)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE employees SET employment_type = 'company_owner' WHERE id = :id"), {"id": employee_id})
    assert (refusal.sqlstate, refusal.constraint) == ("23514", EMPLOYEE_ONLY)
    await session.execute(
      text("UPDATE employees SET employment_type = 'company_owner', fora_fok_id = NULL, fora_fok_start_date = NULL WHERE id = :id"), {"id": employee_id}
    )
    assert await scalar(session, "SELECT employment_type FROM employees WHERE id = :id", id=employee_id) == "company_owner"
