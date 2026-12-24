"""Port of tests/pg/payslip-text-rows.pg.test.ts (20261014233000_payslip_text_rows and 20261014233100).

salary_line_items accepts item_type 'text', and salary_line_items_text_row binds it to words only: amount 0, no quantity,
unit price or account, every flag false, a non-blank text. Money rows are untouched by it. employee_recurring_lines
accepts a 'text' row (amount 0, no account) while deductions keep the negative-amount rule. All the CHECKs are
validated."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.payroll import insert_employee, insert_row, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FLAGS = {"is_taxable": False, "is_avgift_basis": False, "is_vacation_basis": False, "is_gross_deduction": False, "is_net_deduction": False}
VALID_TEXT_ROW: dict[str, Any] = {
  "item_type": "text",
  "description": "Lönen består av grundlön och tillägg enligt kollektivavtal",
  "quantity": None,
  "unit_price": None,
  "amount": 0,
  "account_number": None,
  **FLAGS,
}
MONEY_ROW: dict[str, Any] = {
  "item_type": "other",
  "account_number": "7010",
  "is_taxable": True,
  "is_avgift_basis": True,
  "is_vacation_basis": True,
}


@dataclass(frozen=True, slots=True)
class Payroll:
  user_id: UUID
  company_id: UUID
  employee_id: UUID


async def _seed_employee(session: AsyncSession) -> Payroll:
  seeded = await seed_company(session)
  return Payroll(seeded.user_id, seeded.company_id, await insert_employee(session, seeded.company_id, seeded.user_id))


async def _seed_payslip(session: AsyncSession) -> tuple[UUID, UUID]:
  """One draft run with one employee on it: the company and the payslip (salary_run_employees) id."""
  p = await _seed_employee(session)
  run_id = await insert_salary_run(session, p.company_id, p.user_id)
  return p.company_id, await insert_run_employee(session, p.company_id, run_id, p.employee_id)


async def _insert_salary_line(session: AsyncSession, payslip: tuple[UUID, UUID], **fields: Any) -> UUID:
  line_id = uuid4()
  company_id, sre_id = payslip
  await insert_row(session, "salary_line_items", {"id": line_id, "salary_run_employee_id": sre_id, "company_id": company_id, **VALID_TEXT_ROW, **fields})
  return line_id


async def _insert_recurring_line(session: AsyncSession, p: Payroll, item_type: str, amount: str, account: str | None = None) -> UUID:
  line_id = uuid4()
  await insert_row(
    session,
    "employee_recurring_lines",
    {
      "id": line_id,
      "employee_id": p.employee_id,
      "company_id": p.company_id,
      "user_id": p.user_id,
      "item_type": item_type,
      "description": "Lönen består av grundlön enligt avtal",
      "amount": Decimal(amount),
      "account_number": account,
      "valid_from": date(2026, 1, 1),
    },
  )
  return line_id


async def _validated(session: AsyncSession, table: str, names: list[str]) -> dict[str, bool]:
  rows = await session.execute(
    text("SELECT conname, convalidated FROM pg_constraint WHERE conrelid = CAST(CAST(:t AS text) AS regclass) AND conname = ANY(:names)"),
    {"t": f"public.{table}", "names": names},
  )
  return {row[0]: row[1] for row in rows}


class TestSalaryLineItemsTextRows:
  async def test_accepts_a_text_row_words_only_amount_0_no_quantity_price_account_or_flags(self, session: AsyncSession) -> None:
    line_id = await _insert_salary_line(session, await _seed_payslip(session))
    row = (await session.execute(text(f"SELECT {', '.join(VALID_TEXT_ROW)} FROM salary_line_items WHERE id = :id"), {"id": line_id})).mappings().one()
    assert dict(row) == VALID_TEXT_ROW

  @pytest.mark.parametrize(
    "fields",
    [
      pytest.param({"amount": 100}, id="a positive amount"),
      pytest.param({"amount": Decimal("-0.01")}, id="a negative amount"),
      pytest.param({"quantity": 1}, id="a quantity"),
      pytest.param({"unit_price": 250}, id="a unit price"),
      pytest.param({"account_number": "7010"}, id="an account"),
      *(pytest.param({flag: True}, id=flag) for flag in FLAGS),
      pytest.param({"description": ""}, id="an empty description"),
      pytest.param({"description": "   "}, id="a whitespace-only description"),
      pytest.param({"description": "\t\n\r "}, id="a description of tabs and line breaks"),
    ],
  )
  async def test_refuses_a_text_row_with(self, session: AsyncSession, fields: dict[str, Any]) -> None:
    payslip = await _seed_payslip(session)
    async with refused(session) as refusal:
      await _insert_salary_line(session, payslip, **fields)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "salary_line_items_text_row")

  async def test_refuses_turning_an_existing_text_row_into_a_money_row_in_place(self, session: AsyncSession) -> None:
    line_id = await _insert_salary_line(session, await _seed_payslip(session))
    async with refused(session) as refusal:
      await session.execute(text("UPDATE salary_line_items SET amount = 500 WHERE id = :id"), {"id": line_id})
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "salary_line_items_text_row")

  async def test_leaves_money_rows_alone_an_other_row_with_amount_0_quantity_price_account_and_flags_inserts(self, session: AsyncSession) -> None:
    payslip = await _seed_payslip(session)
    zero = await _insert_salary_line(session, payslip, **MONEY_ROW, description="Övrigt", quantity=1, unit_price=0, amount=0)
    paid = await _insert_salary_line(session, payslip, **MONEY_ROW, description="Övrigt tillägg", quantity=2, unit_price=250, amount=500)
    rows = await session.execute(text("SELECT id, amount FROM salary_line_items WHERE salary_run_employee_id = :sre"), {"sre": payslip[1]})
    assert {row[0]: row[1] for row in rows} == {zero: 0, paid: 500}

  async def test_still_refuses_an_unknown_item_type(self, session: AsyncSession) -> None:
    payslip = await _seed_payslip(session)
    async with refused(session) as refusal:
      await _insert_salary_line(session, payslip, item_type="textrad")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "salary_line_items_item_type_check")

  async def test_both_salary_line_items_checks_are_validated(self, session: AsyncSession) -> None:
    names = ["salary_line_items_item_type_check", "salary_line_items_text_row"]
    assert await _validated(session, "salary_line_items", names) == dict.fromkeys(names, True)


class TestEmployeeRecurringLinesTextRows:
  async def test_accepts_a_text_row_with_amount_0_and_no_account(self, session: AsyncSession) -> None:
    await _insert_recurring_line(session, await _seed_employee(session), "text", "0")

  @pytest.mark.parametrize(
    ("amount", "account"),
    [pytest.param("100", None, id="a positive amount"), pytest.param("-100", None, id="a negative amount"), pytest.param("0", "7010", id="an account")],
  )
  async def test_refuses_a_text_row_with(self, session: AsyncSession, amount: str, account: str | None) -> None:
    p = await _seed_employee(session)
    async with refused(session) as refusal:
      await _insert_recurring_line(session, p, "text", amount, account)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "employee_recurring_lines_text_row")

  async def test_keeps_the_negative_amount_rule_for_deductions(self, session: AsyncSession) -> None:
    p = await _seed_employee(session)
    for item_type, amount in (("gross_deduction_other", "0"), ("net_deduction_union", "250")):
      async with refused(session) as refusal:
        await _insert_recurring_line(session, p, item_type, amount)
      assert (refusal.sqlstate, refusal.constraint) == ("23514", "employee_recurring_lines_amount_sign")
    await _insert_recurring_line(session, p, "gross_deduction_other", "-670.17", "7399")

  async def test_still_refuses_non_deduction_money_types_such_as_other(self, session: AsyncSession) -> None:
    p = await _seed_employee(session)
    async with refused(session) as refusal:
      await _insert_recurring_line(session, p, "other", "-500")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "employee_recurring_lines_item_type_check")

  async def test_all_three_checks_are_validated(self, session: AsyncSession) -> None:
    names = ["employee_recurring_lines_amount_sign", "employee_recurring_lines_item_type_check", "employee_recurring_lines_text_row"]
    assert await _validated(session, "employee_recurring_lines", names) == dict.fromkeys(names, True)
