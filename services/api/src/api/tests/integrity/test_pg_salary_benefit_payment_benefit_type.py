"""Port of tests/pg/salary-benefit-payment-benefit-type.pg.test.ts (20261028030447, crm#1492): a benefit payment names
the benefit it pays for.

benefit_type on employee_recurring_lines and salary_line_items is allowed on item_type 'net_deduction_benefit_payment'
only, in employee_benefits' vocabulary. NULL stays valid everywhere (every existing row)."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID

import pytest
from api.tests.fixtures.payroll import insert_employee, insert_row, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAYMENT = "net_deduction_benefit_payment"


@dataclass(frozen=True, slots=True)
class Payslip:
  company_id: UUID
  user_id: UUID
  employee_id: UUID
  sre_id: UUID


async def _seed(session: AsyncSession) -> Payslip:
  s = await seed_company(session)
  employee_id = await insert_employee(session, s.company_id, s.user_id)
  run_id = await insert_salary_run(session, s.company_id, s.user_id)
  return Payslip(s.company_id, s.user_id, employee_id, await insert_run_employee(session, s.company_id, run_id, employee_id))


async def _insert_recurring(session: AsyncSession, p: Payslip, item_type: str, benefit_type: str | None) -> None:
  await insert_row(
    session,
    "employee_recurring_lines",
    {
      "employee_id": p.employee_id,
      "company_id": p.company_id,
      "user_id": p.user_id,
      "item_type": item_type,
      "description": "Avdrag",
      "amount": -1000,
      "valid_from": date(2026, 1, 1),
      "benefit_type": benefit_type,
    },
  )


async def _insert_payslip_line(session: AsyncSession, p: Payslip, item_type: str, benefit_type: str | None) -> None:
  await insert_row(
    session,
    "salary_line_items",
    {
      "salary_run_employee_id": p.sre_id,
      "company_id": p.company_id,
      "item_type": item_type,
      "description": "Avdrag",
      "amount": -1000,
      "is_taxable": False,
      "is_avgift_basis": False,
      "is_vacation_basis": False,
      "is_gross_deduction": False,
      "is_net_deduction": True,
      "benefit_type": benefit_type,
    },
  )


class TestBenefitTypeOnABenefitPayment:
  async def test_accepts_a_payment_naming_any_benefit_type_on_the_recurring_line_and_the_payslip_row(self, session: AsyncSession) -> None:
    p = await _seed(session)
    for benefit_type in ("bike", "car", "meals", "housing", "wellness", "other"):
      await _insert_recurring(session, p, PAYMENT, benefit_type)
      await _insert_payslip_line(session, p, PAYMENT, benefit_type)

  async def test_keeps_null_valid_on_every_item_type(self, session: AsyncSession) -> None:
    p = await _seed(session)
    await _insert_recurring(session, p, PAYMENT, None)
    await _insert_recurring(session, p, "net_deduction_other", None)
    await _insert_payslip_line(session, p, "net_deduction_other", None)

  async def test_refuses_a_benefit_on_another_item_type_and_an_unknown_benefit(self, session: AsyncSession) -> None:
    p = await _seed(session)
    for insert, item_type, benefit_type in (
      (_insert_recurring, "net_deduction_other", "car"),
      (_insert_payslip_line, "net_deduction_union", "car"),
      (_insert_recurring, PAYMENT, "benefit_car"),
      (_insert_payslip_line, PAYMENT, "fuel"),
    ):
      async with refused(session) as refusal:
        await insert(session, p, item_type, benefit_type)
      assert refusal.sqlstate == "23514", (item_type, benefit_type)
      assert "benefit_type" in (refusal.constraint or ""), (item_type, benefit_type)
