"""Port of tests/pg/salary-vacation-pay-source.pg.test.ts (4 cases): 20261023142500 (salary_line_items.calculation_source
gains 'vacation_pay'), validated by 20261023142600.

The rows the run calculation derives from vacation days taken (semestertillägg, semesterlön, semesterlöneavdrag,
obetald semester: api.salary.vacation_days_pay) carry calculation_source 'vacation_pay', allowed on item_type
'vacation' only. NULL (manual) and 'vacation_compensation' are accepted as before; anything else is refused."""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.payroll import insert_employee, insert_row, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import constraint_definition, refused, scalar, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SOURCE_CHECK = "salary_line_items_calculation_source_check"


async def _seed_payslip(session: AsyncSession) -> tuple[UUID, UUID]:
  s = await seed_company(session)
  employee_id = await insert_employee(session, s.company_id, s.user_id, employment_type="employee", employment_degree=100, salary_type="monthly")
  run_id = await insert_salary_run(session, s.company_id, s.user_id, period_month=7, payment_date=date(2026, 7, 25))
  return s.company_id, await insert_run_employee(session, s.company_id, run_id, employee_id, monthly_salary=40000)


async def _insert_line(
  session: AsyncSession, payslip: tuple[UUID, UUID], item_type: str, amount: Decimal, source: str | None, *, is_gross_deduction: bool = False
) -> None:
  company_id, sre_id = payslip
  await insert_row(
    session,
    "salary_line_items",
    {
      "id": uuid4(),
      "salary_run_employee_id": sre_id,
      "company_id": company_id,
      "item_type": item_type,
      "description": "Rad",
      "amount": amount,
      "is_taxable": True,
      "is_avgift_basis": True,
      "is_vacation_basis": False,
      "is_gross_deduction": is_gross_deduction,
      "is_net_deduction": False,
      "calculation_source": source,
    },
  )


async def _line_count(session: AsyncSession, payslip: tuple[UUID, UUID]) -> int:
  return await scalar(session, "SELECT count(*) FROM salary_line_items WHERE salary_run_employee_id = :id", id=payslip[1])


class TestVacationPaySource:
  async def test_is_validated_and_names_the_new_value_with_its_item_type(self, session: AsyncSession) -> None:
    definition, validated = await constraint_definition(session, "salary_line_items", SOURCE_CHECK)
    assert validated is True
    assert "vacation_compensation" in definition
    assert "vacation_pay" in definition
    assert "item_type = 'vacation'" in definition

  async def test_accepts_the_derived_vacation_rows_a_semestertillagg_and_a_semesterloneavdrag(self, session: AsyncSession) -> None:
    payslip = await _seed_payslip(session)
    # 5 paid days x 0,43 % x 40 000 kr = 860 kr; 5 days x 1 904,76 kr = 9 523,80 kr.
    await _insert_line(session, payslip, "vacation", Decimal(860), "vacation_pay")
    await _insert_line(session, payslip, "vacation", Decimal("-9523.80"), "vacation_pay", is_gross_deduction=True)
    assert await _line_count(session, payslip) == 2

  async def test_keeps_accepting_a_manual_row_and_the_semesterersattning_provenance(self, session: AsyncSession) -> None:
    payslip = await _seed_payslip(session)
    await _insert_line(session, payslip, "vacation", Decimal(0), None)
    await _insert_line(session, payslip, "semesterersattning", Decimal(3600), "vacation_compensation")
    assert await _line_count(session, payslip) == 2

  async def test_refuses_vacation_pay_on_any_other_item_type_and_an_unknown_value(self, session: AsyncSession) -> None:
    payslip = await _seed_payslip(session)
    for item_type, source in (
      ("semesterersattning", "vacation_pay"),
      ("other", "vacation_pay"),
      ("unpaid_leave", "vacation_pay"),
      ("monthly_salary", "vacation_pay"),
      ("vacation", "vacation_days"),
    ):
      async with refused(session) as refusal:
        await _insert_line(session, payslip, item_type, Decimal(860), source)
      assert (refusal.sqlstate, refusal.constraint) == ("23514", SOURCE_CHECK), (item_type, source)
