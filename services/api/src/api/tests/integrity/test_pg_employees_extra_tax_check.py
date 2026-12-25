"""Port of tests/pg/employees-extra-tax-check.pg.test.ts (20261014234000_employees_extra_tax_withholding.sql, förhöjt
skatteavdrag per employee, SFL 11 kap. 22 §).

The application refuses both forms at once (api.salary.extra_tax), but two edits that each set one form can interleave,
and a direct write never sees the validator. The constraints are the backstop: whole kronor 1 to 1 000 000, a percentage
above 0 up to 100, at most one form set (SQLSTATE 23514 naming employees_extra_tax_one_form_check, which the services
key on), and salary_run_employees.extra_tax_withheld NOT NULL, default 0, never negative."""

from decimal import Decimal
from uuid import UUID

import pytest
from api.tests.fixtures.payroll import insert_employee
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ONE_FORM = "employees_extra_tax_one_form_check"


async def _insert(session: AsyncSession, seeded: Seeded, amount: int | None, percentage: str | None) -> UUID:
  return await insert_employee(
    session,
    seeded.company_id,
    seeded.user_id,
    extra_tax_amount=amount,
    extra_tax_percentage=None if percentage is None else Decimal(percentage),
  )


async def _extra_tax(session: AsyncSession, employee_id: UUID) -> tuple[int | None, Decimal | None]:
  row = (await session.execute(text("SELECT extra_tax_amount, extra_tax_percentage FROM employees WHERE id = :id"), {"id": employee_id})).one()
  return row[0], row[1]


class TestEmployeesExtraTaxAmount:
  async def test_accepts_whole_kronor_from_1_to_1_000_000(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    assert await _extra_tax(session, await _insert(session, seeded, 1, None)) == (1, None)
    assert await _extra_tax(session, await _insert(session, seeded, 1_000_000, None)) == (1_000_000, None)

  @pytest.mark.parametrize("amount", [0, -500, 1_000_001])
  async def test_rejects(self, session: AsyncSession, amount: int) -> None:
    seeded = await seed_company(session)
    async with refused(session) as refusal:
      await _insert(session, seeded, amount, None)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "employees_extra_tax_amount_check")


class TestEmployeesExtraTaxPercentage:
  async def test_accepts_above_0_up_to_100(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for percentage in ("45", "100", "0.01"):
      assert await _extra_tax(session, await _insert(session, seeded, None, percentage)) == (None, Decimal(percentage))

  @pytest.mark.parametrize("percentage", ["0", "-1", "100.01"])
  async def test_rejects(self, session: AsyncSession, percentage: str) -> None:
    seeded = await seed_company(session)
    async with refused(session) as refusal:
      await _insert(session, seeded, None, percentage)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "employees_extra_tax_percentage_check")


class TestOneFormAtATime:
  async def test_rejects_both_forms_on_insert(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with refused(session) as refusal:
      await _insert(session, seeded, 500, "45")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", ONE_FORM)
    assert refusal.message.splitlines()[0] == f'new row for relation "employees" violates check constraint "{ONE_FORM}"'

  async def test_rejects_setting_the_other_form_on_update_the_concurrent_edit_shape(self, session: AsyncSession) -> None:
    employee_id = await _insert(session, await seed_company(session), 500, None)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE employees SET extra_tax_percentage = 45 WHERE id = :id"), {"id": employee_id})
    assert (refusal.sqlstate, refusal.constraint) == ("23514", ONE_FORM)
    assert await _extra_tax(session, employee_id) == (500, None)

  async def test_accepts_switching_the_form_in_one_statement(self, session: AsyncSession) -> None:
    employee_id = await _insert(session, await seed_company(session), 500, None)
    await session.execute(text("UPDATE employees SET extra_tax_amount = NULL, extra_tax_percentage = 45 WHERE id = :id"), {"id": employee_id})
    assert await _extra_tax(session, employee_id) == (None, Decimal("45"))


class TestSalaryRunEmployeesExtraTaxWithheld:
  async def test_is_not_null_with_default_0_and_refuses_a_negative_value(self, session: AsyncSession) -> None:
    columns = await session.execute(
      text("""
        SELECT is_nullable, column_default FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'salary_run_employees' AND column_name = 'extra_tax_withheld'
      """)
    )
    assert [tuple(row) for row in columns] == [("NO", "0")]
    check = await scalar(
      session,
      """
        SELECT pg_get_constraintdef(oid) FROM pg_constraint
         WHERE conname = 'salary_run_employees_extra_tax_withheld_check' AND conrelid = 'public.salary_run_employees'::regclass
      """,
    )
    assert "extra_tax_withheld >= (0)::numeric" in (check or "")
