"""Port of src/lib/salary/__tests__/payslip-line-flags.test.ts (43 cases): the flags of a payslip row follow from what
the row is, so a row of one type means the same whichever door wrote it. The table below is written out by hand from
the dashboard's catalogue, the copy that was right: the API and MCP doors used to default every type to pay.

Skatteverket's API is offline (conftest), so the calculation prices the tax from the bundled 2026 tables, the ones the
TS fixture served as the API's answer.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.common.api_schemas.salary import CreateSalaryLineItemSchema, UpdateSalaryLineItemSchema
from api.common.zod import safe_parse, zod_output
from api.models.user import User
from api.salary.payslip_lines import create_payslip_line, update_payslip_line
from api.salary.run_calculation import run_salary_calculation
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_run, insert_run_employee, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

FLAGS = ("is_taxable", "is_avgift_basis", "is_vacation_basis", "is_gross_deduction", "is_net_deduction")


def flags(*values: int) -> dict[str, bool]:
  return {name: value == 1 for name, value in zip(FLAGS, values, strict=True)}


CASES: list[tuple[str, int, dict[str, bool]]] = [
  ("bonus", 1000, flags(1, 1, 1, 0, 0)),
  ("commission", 1000, flags(1, 1, 1, 0, 0)),
  ("overtime", 1000, flags(1, 1, 1, 0, 0)),
  ("other", 1000, flags(1, 1, 1, 0, 0)),
  ("correction", -1000, flags(1, 1, 1, 0, 0)),
  ("semesterersattning", 1000, flags(1, 1, 0, 0, 0)),
  ("traktamente_taxable", 1000, flags(1, 1, 0, 0, 0)),
  ("mileage_taxable", 1000, flags(1, 1, 0, 0, 0)),
  ("traktamente_taxfree", 1000, flags(0, 0, 0, 0, 0)),
  ("mileage_taxfree", 1000, flags(0, 0, 0, 0, 0)),
  ("benefit_meals", 1000, flags(1, 1, 0, 0, 0)),
  ("benefit_other", 1000, flags(1, 1, 0, 0, 0)),
  ("gross_deduction_other", -1000, flags(1, 1, 0, 1, 0)),
  ("gross_deduction_pension", -1000, flags(1, 1, 0, 1, 0)),
  ("net_deduction_advance", -1000, flags(0, 0, 0, 0, 1)),
  ("net_deduction_union", -1000, flags(0, 0, 0, 0, 1)),
  ("net_deduction_other", -1000, flags(0, 0, 0, 0, 1)),
  ("vacation", 1000, flags(1, 1, 0, 0, 0)),
]


async def draft(session: AsyncSession, company: UUID, user: User) -> tuple[str, UUID]:
  """A draft September 2026 run with one employee on 40 000 kr, tax table 33, procentregeln, no net rounding."""
  await session.execute(
    text("UPDATE company_settings SET salary_net_rounding = false, salary_vacation_year_basis = 'calendar' WHERE company_id = :c"), {"c": company}
  )
  run_id = await insert_run(session, company, user.id, period_month=9, voucher_series="A")
  employee_id = await insert_employee(
    session,
    company,
    user.id,
    personnummer="198504120000",
    employment_start=date(2019, 3, 1),
    monthly_salary=40000,
    tax_table_number=33,
    tax_column=1,
    vacation_rule="procentregeln",
  )
  sre = await insert_run_employee(session, company, run_id, employee_id, monthly_salary=40000)
  await insert_line_item(session, company, sre, item_type="monthly_salary", description="Grundlön", amount=40000)
  return str(run_id), sre


def stored_flags(line: dict[str, Any]) -> dict[str, bool]:
  return {name: line[name] for name in FLAGS}


@pytest.mark.asyncio
class TestARowWrittenThroughTheLineCommands:
  @pytest.mark.parametrize("contradicting", [False, True], ids=["no_flags_sent", "contradicting_flags_sent"])
  @pytest.mark.parametrize(("item_type", "amount", "expected"), CASES, ids=[c[0] for c in CASES])
  async def test_carries_the_flags_of_its_type_whatever_the_caller_sends(
    self, session: AsyncSession, company: UUID, user: User, item_type: str, amount: int, expected: dict[str, bool], contradicting: bool
  ) -> None:
    run_id, sre = await draft(session, company, user)
    sent = {name: not value for name, value in expected.items()} if contradicting else {}
    result = await create_payslip_line(
      session,
      company_id=company,
      salary_run_id=run_id,
      target={"salaryRunEmployeeId": str(sre)},
      body={"item_type": item_type, "description": "x", "amount": amount, "sort_order": 0, **sent},
    )
    assert result["ok"] is True, result
    assert stored_flags(result["data"]) == expected
    assert stored_flags(await row(session, "salary_line_items", result["data"]["id"])) == expected

  async def test_the_api_takes_no_flags(self) -> None:
    created = safe_parse(
      CreateSalaryLineItemSchema,
      {"salary_run_employee_id": "11111111-1111-4111-8111-111111111111", "item_type": "bonus", "description": "x", "is_taxable": False},
    )
    assert created.success
    assert "is_taxable" not in zod_output(created.data)
    updated = safe_parse(UpdateSalaryLineItemSchema, {"is_net_deduction": True})
    assert updated.success
    assert "is_net_deduction" not in zod_output(updated.data)

  async def test_a_patch_cannot_change_the_flags_a_change_of_type_brings_the_new_types(self, session: AsyncSession, company: UUID, user: User) -> None:
    run_id, sre = await draft(session, company, user)
    line_id = str(await insert_line_item(session, company, sre, item_type="bonus", description="Bonus", amount=1000))
    flagged = await update_payslip_line(
      session, company_id=company, salary_run_id=run_id, line_id=line_id, patch={"is_taxable": False, "is_net_deduction": True}
    )
    assert flagged["ok"] is True
    assert stored_flags(flagged["data"]) == flags(1, 1, 1, 0, 0)

    retyped = await update_payslip_line(
      session, company_id=company, salary_run_id=run_id, line_id=line_id, patch={"item_type": "net_deduction_other", "amount": -1000}
    )
    assert retyped["ok"] is True
    assert stored_flags(await row(session, "salary_line_items", line_id)) == flags(0, 0, 0, 0, 1)


@pytest.mark.asyncio
class TestARowStoredBeforeTheRule:
  # The door defaults the audit proved, stored as they are in production.
  DOOR_DEFAULTS = flags(1, 1, 1, 0, 0)

  @pytest.mark.parametrize(
    ("item_type", "amount", "expected", "column", "figure"),
    [
      # No flags from the door: the deduction never left the pay.
      ("net_deduction_other", -500, flags(0, 0, 0, 0, 1), "net_salary", 31_098),
      # Semesterlön earns no semesterlön: 12 % of 40 000.
      ("vacation", 5000, flags(1, 1, 0, 0, 0), "vacation_accrual", 4800),
      ("benefit_other", 2000, flags(1, 1, 0, 0, 0), "vacation_accrual", 4800),
      ("mileage_taxfree", 500, flags(0, 0, 0, 0, 0), "vacation_accrual", 4800),
      ("traktamente_taxable", 900, flags(1, 1, 0, 0, 0), "vacation_accrual", 4800),
    ],
  )
  async def test_is_calculated_as_its_type_and_stored_right_again(
    self, session: AsyncSession, company: UUID, user: User, item_type: str, amount: int, expected: dict[str, bool], column: str, figure: int
  ) -> None:
    run_id, sre = await draft(session, company, user)
    line_id = await insert_line_item(session, company, sre, item_type=item_type, description="x", amount=amount, **self.DOOR_DEFAULTS)
    result = await run_salary_calculation(session, company_id=company, salary_run_id=run_id, log=structlog.get_logger("test"), request_id="r")
    assert result.ok, result
    assert (await row(session, "salary_run_employees", sre))[column] == figure
    assert stored_flags(await row(session, "salary_line_items", line_id)) == expected
