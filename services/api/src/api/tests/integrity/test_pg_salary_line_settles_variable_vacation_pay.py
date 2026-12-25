"""Port of tests/pg/salary-line-settles-variable-vacation-pay.pg.test.ts: 20261125180000
(salary_line_items.settles_variable_vacation_pay), validated by 20261125180100.

The mark says a row pays semesterlön for rörliga lönedelar with the salary under a central kollektivavtal
(Semesterlagen 2 a § andra stycket, api.salary.variable_vacation_pay). It defaults to false and is allowed only on a
manual semesterersättning row: never on the engine's own payout row, which is the payment it replaces, and never on
another type."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.payroll import insert_employee, insert_row, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import constraint_definition, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTLES_CHECK = "salary_line_items_settles_variable_vacation_pay_check"


async def _seed_payslip(session: AsyncSession) -> tuple[UUID, UUID]:
  s = await seed_company(session)
  employee_id = await insert_employee(session, s.company_id, s.user_id, employment_type="employee", employment_degree=100, salary_type="monthly")
  run_id = await insert_salary_run(session, s.company_id, s.user_id, period_month=11, payment_date=date(2026, 11, 25))
  return s.company_id, await insert_run_employee(session, s.company_id, run_id, employee_id, monthly_salary=40000)


async def _insert_line(session: AsyncSession, payslip: tuple[UUID, UUID], item_type: str, **columns: Any) -> UUID:
  company_id, sre_id = payslip
  line_id = uuid4()
  await insert_row(
    session,
    "salary_line_items",
    {
      "id": line_id,
      "salary_run_employee_id": sre_id,
      "company_id": company_id,
      "item_type": item_type,
      "description": "Rad",
      "amount": 600,
      "is_taxable": True,
      "is_avgift_basis": True,
      "is_vacation_basis": False,
      "is_gross_deduction": False,
      "is_net_deduction": False,
      **columns,
    },
  )
  return line_id


async def _settles(session: AsyncSession, line_id: UUID) -> bool:
  return await scalar(session, "SELECT settles_variable_vacation_pay FROM salary_line_items WHERE id = :id", id=line_id)


class TestSettlesVariableVacationPay:
  async def test_is_validated_and_names_semesterersattning_and_the_manual_provenance(self, session: AsyncSession) -> None:
    definition, validated = await constraint_definition(session, "salary_line_items", SETTLES_CHECK)
    assert validated is True
    assert "semesterersattning" in definition
    assert "calculation_source IS NULL" in definition

  async def test_defaults_to_false_so_a_row_written_without_it_keeps_its_meaning(self, session: AsyncSession) -> None:
    payslip = await _seed_payslip(session)
    assert await _settles(session, await _insert_line(session, payslip, "bonus")) is False
    engine_row = await _insert_line(session, payslip, "semesterersattning", calculation_source="vacation_compensation")
    assert await _settles(session, engine_row) is False

  async def test_accepts_the_mark_on_a_manual_semesterersattning_row(self, session: AsyncSession) -> None:
    line_id = await _insert_line(session, await _seed_payslip(session), "semesterersattning", settles_variable_vacation_pay=True)
    assert await _settles(session, line_id) is True

  async def test_refuses_the_mark_on_the_engines_own_payout_row_and_on_any_other_type(self, session: AsyncSession) -> None:
    payslip = await _seed_payslip(session)
    refused_lines: tuple[tuple[str, dict[str, Any]], ...] = (
      ("semesterersattning", {"calculation_source": "vacation_compensation"}),
      ("bonus", {}),
      ("other", {}),
      ("overtime", {}),
      ("vacation", {}),
    )
    for item_type, columns in refused_lines:
      async with refused(session) as refusal:
        await _insert_line(session, payslip, item_type, settles_variable_vacation_pay=True, **columns)
      assert (refusal.sqlstate, refusal.constraint) == ("23514", SETTLES_CHECK), item_type

  async def test_refuses_retyping_a_marked_row_away_from_semesterersattning(self, session: AsyncSession) -> None:
    line_id = await _insert_line(session, await _seed_payslip(session), "semesterersattning", settles_variable_vacation_pay=True)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE salary_line_items SET item_type = 'bonus' WHERE id = :id"), {"id": line_id})
    assert (refusal.sqlstate, refusal.constraint) == ("23514", SETTLES_CHECK)
