"""Port of src/lib/salary/__tests__/employees-vacation-pay-rate.pg.test.ts (4 cases): the employees.vacation_pay_rate
CHECK. A kollektivavtal semesterlön rate is a fraction between the statutory floor (0.12) and 0.30; NULL means
statutory. Below the floor is illegal (Semesterlagen 16 b §), above 0.30 is a unit typo (13.5 entered raw)."""

import random
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_employee(session: AsyncSession, seeded: Seeded, vacation_pay_rate: Decimal | None) -> UUID:
  employee_id = uuid4()
  # A synthetic 12-digit personnummer, unique per row (personnummer is unique per company).
  pnr = f"19900101{random.randint(0, 9999):04d}"
  await session.execute(
    text("""
      INSERT INTO employees (id, user_id, company_id, first_name, last_name, personnummer, personnummer_last4, employment_start,
                             monthly_salary, tax_table_number, vacation_pay_rate)
      VALUES (:id, :u, :c, 'Test', 'Person', :p, :l, '2026-01-01', 30000, 32, :r)
    """),
    {"id": employee_id, "u": seeded.user_id, "c": seeded.company_id, "p": pnr, "l": pnr[-4:], "r": vacation_pay_rate},
  )
  return employee_id


async def test_accepts_null_and_a_kollektivavtal_rate_inside_the_bounds(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  null_id = await _insert_employee(session, seeded, None)
  cba_id = await _insert_employee(session, seeded, Decimal("0.135"))
  rows = (
    await session.execute(
      text("SELECT id, vacation_pay_rate FROM employees WHERE id = ANY(:ids) ORDER BY vacation_pay_rate NULLS FIRST"), {"ids": [null_id, cba_id]}
    )
  ).all()
  assert [(r[0], r[1]) for r in rows] == [(null_id, None), (cba_id, Decimal("0.135"))]


async def test_rejects_a_rate_below_the_statutory_floor(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  async with refused(session) as refusal:
    await _insert_employee(session, seeded, Decimal("0.1"))
  assert refusal.sqlstate == "23514"


async def test_rejects_a_percentage_entered_raw(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  async with refused(session) as refusal:
    await _insert_employee(session, seeded, Decimal("13.5"))
  assert refusal.sqlstate == "23514"


async def test_accepts_clearing_back_to_null_on_update(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  employee_id = await _insert_employee(session, seeded, Decimal("0.13"))
  await session.execute(text("UPDATE employees SET vacation_pay_rate = NULL WHERE id = :id"), {"id": employee_id})
  assert (await session.execute(text("SELECT vacation_pay_rate FROM employees WHERE id = :id"), {"id": employee_id})).scalar_one() is None
