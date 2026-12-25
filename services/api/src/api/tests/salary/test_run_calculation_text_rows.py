"""Port of src/lib/salary/__tests__/run-calculation-text-rows.test.ts (4 cases): text rows (item_type 'text',
api.salary.text_rows) through the real calculation. A manual text row and a recurring text line are words on the
payslip and nothing else, so the engine input, the computed roster row and the run totals equal those of the same run
without them. The recurring text line is still derived into the run (copied as words only) so the issued payslip keeps
the text it was issued with.

The compared runs live in companies of their own on real rows; `created_at` (the write order) is left out of the
comparison."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from api.salary.line_item_roles import payslip_line_flags
from api.salary.text_rows import RECURRING_TEXT_SORT_ORDER
from api.tests.salary.payroll_fixtures import PayrollDb, Row, draft_run, employee, line, new_payroll, payroll_db, recurring, roster_row

__all__ = ["new_payroll", "payroll_db"]

pytestmark = pytest.mark.asyncio

type NewPayroll = Callable[[], Awaitable[PayrollDb]]

RUN = "run-text-2026-09"
EMP = "emp-anna"
SRE = f"sre-{RUN}-{EMP}"

MANUAL_TEXT = line(SRE, "li-text-manual", "text", "Lön enligt kollektivavtal, se bilaga", 0, **{**payslip_line_flags("text"), "sort_order": 5})
# Created between the two money lines, so its index among the recurring lines is 1, not 0.
RECURRING_TEXT = recurring("rec-text", EMP, "text", "Grundlön 40 000 kr + personligt tillägg 2 000 kr", 0, created_at="2026-01-03T08:00:00Z")


def seed(*, manual_text: bool = False, recurring_text: bool = False) -> dict[str, list[Row]]:
  anna = employee(EMP, first_name="Anna", monthly_salary=42000)
  return {
    "company_settings": [{"salary_net_rounding": True, "salary_calculation_policy": {}}],
    "salary_runs": [draft_run(RUN, 2026, 9, "2026-09-25")],
    "employees": [anna],
    "salary_run_employees": [roster_row(RUN, anna)],
    "salary_line_items": [
      line(SRE, "li-base", "monthly_salary", "Grundlön", 42000),
      line(SRE, "li-bonus", "bonus", "Bonus Q3", 5000, is_vacation_basis=False, sort_order=20),
      *([MANUAL_TEXT] if manual_text else []),
    ],
    "employee_recurring_lines": [
      recurring("rec-union", EMP, "net_deduction_union", "Fackavgift Unionen", -450),
      *([RECURRING_TEXT] if recurring_text else []),
      recurring("rec-pension", EMP, "gross_deduction_pension", "Löneväxling tjänstepension", -3000, account_number="7412", created_at="2026-01-04T08:00:00Z"),
    ],
  }


@dataclass
class PayOutcome:
  """Everything a calculation decides about the pay: engine input, roster row, run totals."""

  engine_calls: list[Row]
  roster: Row
  run: Row
  warnings: list[str]


def _decided(row: Row) -> Row:
  return {key: value for key, value in row.items() if key != "created_at"}


async def pay_outcome(db: PayrollDb, **texts: bool) -> PayOutcome:
  db.company_name = "company-text"
  await db.seed(seed(**texts))
  result = await db.calculate(RUN)
  assert result.ok, result.details
  return PayOutcome(
    engine_calls=db.engine_calls,
    roster=_decided(await db.one("salary_run_employees", SRE)),
    run=_decided(await db.one("salary_runs", RUN)),
    warnings=result.warnings,
  )


async def by_recurring_line(db: PayrollDb, line_id: str) -> list[Row]:
  return [li for li in await db.rows("salary_line_items") if li["source_recurring_line_id"] == line_id]


def picked(row: Row, expected: Row) -> Row:
  return {key: row[key] for key in expected}


class TestTextRowsNeverReachThePay:
  async def test_prices_a_run_with_a_manual_and_a_recurring_text_row_exactly_like_the_run_without_them(
    self, payroll_db: PayrollDb, new_payroll: NewPayroll
  ) -> None:
    plain = await pay_outcome(payroll_db)
    with_text = await pay_outcome(await new_payroll(), manual_text=True, recurring_text=True)

    # The engine saw the same input, line for line: no text row in it.
    assert len(with_text.engine_calls) == 1
    assert with_text.engine_calls == plain.engine_calls
    assert len(with_text.engine_calls[0]["line_items"]) > 0
    assert "text" not in {li["itemType"] for li in with_text.engine_calls[0]["line_items"]}

    # Gross, tax, net, avgifter, the calculation trace: identical.
    assert with_text.roster == plain.roster
    assert all(with_text.roster[column] > 0 for column in ("gross_salary", "tax_withheld", "avgifter_amount"))

    # The run totals and the frozen calculation params: identical.
    assert with_text.run == plain.run
    assert with_text.warnings == plain.warnings

  async def test_a_manual_text_row_alone_and_a_recurring_text_line_alone_each_leave_the_pay_unchanged(
    self, payroll_db: PayrollDb, new_payroll: NewPayroll
  ) -> None:
    plain = await pay_outcome(payroll_db)
    assert await pay_outcome(await new_payroll(), manual_text=True) == plain
    assert await pay_outcome(await new_payroll(), recurring_text=True) == plain

  async def test_derives_a_recurring_text_line_into_the_run_as_words_only_linked_to_its_recurring_line(self, payroll_db: PayrollDb) -> None:
    await pay_outcome(payroll_db, recurring_text=True)

    [derived] = await by_recurring_line(payroll_db, "rec-text")
    expected: dict[str, Any] = {
      "salary_run_employee_id": SRE,
      "company_id": "company-text",
      "item_type": "text",
      "description": "Grundlön 40 000 kr + personligt tillägg 2 000 kr",
      "quantity": None,
      "amount": 0,
      "account_number": None,
      **payslip_line_flags("text"),
      # The only recurring text line: counted among text lines only, so the money lines before it never push it past
      # the semesterersättning (50).
      "sort_order": RECURRING_TEXT_SORT_ORDER,
    }
    assert picked(derived, expected) == expected

    # The money recurring lines are derived as before. Their account is resolved at booking (2794 for a union fee),
    # never cached on the line.
    [union] = await by_recurring_line(payroll_db, "rec-union")
    expected = {"quantity": 1, "amount": -450, "account_number": None, "sort_order": 250}
    assert picked(union, expected) == expected

  async def test_leaves_the_manual_text_row_as_entered_and_keeps_one_copy_of_the_recurring_text_across_recalculations(self, payroll_db: PayrollDb) -> None:
    await pay_outcome(payroll_db, manual_text=True, recurring_text=True)
    assert (await payroll_db.calculate(RUN)).ok

    assert len(await by_recurring_line(payroll_db, "rec-text")) == 1
    [manual] = [li for li in await payroll_db.rows("salary_line_items") if li["id"] == "li-text-manual"]
    assert picked(manual, MANUAL_TEXT) == MANUAL_TEXT
    assert (manual["quantity"], manual["unit_price"], manual["account_number"], manual["calculation_source"]) == (None, None, None, None)
