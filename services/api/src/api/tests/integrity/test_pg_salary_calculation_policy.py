"""Port of tests/pg/salary-calculation-policy.pg.test.ts: 20260919120000 (salary_line_items.calculation_source),
20260919120100 (company_settings.salary_calculation_policy) and 20260919120200 (salary_line_items.one_off_tax_percent),
validated by 20260919120300.

- the policy column defaults to {} and its CHECK closes both the key set and each convention's enum, mirroring
  SalaryCalculationPolicySchema;
- one_off_tax_percent is only accepted on a positive taxable addition of an eligible wage type, mirroring
  validate_one_off_tax_line;
- calculation_source is NULL or 'vacation_compensation'."""

import json
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.payroll import insert_employee, insert_row, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import constraint_definition, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POLICY_CHECK = "company_settings_salary_calculation_policy_check"
ONE_OFF_CHECK = "salary_line_items_one_off_tax_percent_check"
SOURCE_CHECK = "salary_line_items_calculation_source_check"


async def _seed_settings(session: AsyncSession) -> UUID:
  company_id = (await seed_company(session)).company_id
  await insert_row(session, "company_settings", {"company_id": company_id})
  return company_id


async def _set_policy(session: AsyncSession, company_id: UUID, policy: Any) -> None:
  await session.execute(
    text("UPDATE company_settings SET salary_calculation_policy = CAST(:p AS jsonb) WHERE company_id = :c"), {"c": company_id, "p": json.dumps(policy)}
  )


async def _seed_payslip(session: AsyncSession) -> tuple[UUID, UUID]:
  s = await seed_company(session)
  employee_id = await insert_employee(session, s.company_id, s.user_id)
  run_id = await insert_salary_run(session, s.company_id, s.user_id)
  return s.company_id, await insert_run_employee(session, s.company_id, run_id, employee_id)


async def _insert_line(session: AsyncSession, payslip: tuple[UUID, UUID], item_type: str, amount: int, **columns: Any) -> None:
  company_id, sre_id = payslip
  await insert_row(
    session,
    "salary_line_items",
    {
      "salary_run_employee_id": sre_id,
      "company_id": company_id,
      "item_type": item_type,
      "description": "Rad",
      "amount": amount,
      "is_taxable": True,
      "is_avgift_basis": True,
      "is_vacation_basis": False,
      "is_gross_deduction": False,
      "is_net_deduction": False,
      **columns,
    },
  )


class TestSalaryCalculationPolicy:
  async def test_defaults_to_the_empty_object_every_convention_at_its_default(self, session: AsyncSession) -> None:
    company_id = await _seed_settings(session)
    assert await scalar(session, "SELECT salary_calculation_policy FROM company_settings WHERE company_id = :c", c=company_id) == {}

  async def test_accepts_every_convention_at_either_value_as_one_object(self, session: AsyncSession) -> None:
    company_id = await _seed_settings(session)
    await _set_policy(
      session,
      company_id,
      {
        "partial_month": "annual_calendar_days",
        "sick_rate": "annual_hourly",
        "long_leave": "calendar_after_five_workdays",
        "leave_context": "through_deviation_end",
        "net_rounding": "nearest",
        "one_off_tax_rounding": "nearest",
      },
    )
    await _set_policy(session, company_id, {"sick_rate": "daily_divisor"})

  async def test_rejects_a_non_object_an_unknown_key_and_a_misspelled_value(self, session: AsyncSession) -> None:
    company_id = await _seed_settings(session)
    for bad in (
      [],
      "workdays",
      {"partial_month": "workdays", "unknown": "x"},
      {"sick_rate": "anual_hourly"},
      {"net_rounding": "down"},
      {"long_leave": "calendar"},
    ):
      async with refused(session) as refusal:
        await _set_policy(session, company_id, bad)
      assert (refusal.sqlstate, refusal.constraint) == ("23514", POLICY_CHECK), bad


class TestOneOffTaxPercent:
  async def test_is_validated_and_defaults_to_null(self, session: AsyncSession) -> None:
    definition, validated = await constraint_definition(session, "salary_line_items", ONE_OFF_CHECK)
    assert "semesterersattning" in definition
    assert validated
    payslip = await _seed_payslip(session)
    await _insert_line(session, payslip, "bonus", 5000)
    rows = await session.execute(text("SELECT one_off_tax_percent FROM salary_line_items WHERE salary_run_employee_id = :s"), {"s": payslip[1]})
    assert rows.scalars().all() == [None]

  async def test_accepts_a_percentage_on_a_positive_taxable_bonus_commission_other_correction_or_semesterersattning(self, session: AsyncSession) -> None:
    payslip = await _seed_payslip(session)
    for item_type in ("bonus", "commission", "other", "correction", "semesterersattning"):
      await _insert_line(session, payslip, item_type, 2500, one_off_tax_percent=30)
    await _insert_line(session, payslip, "bonus", 1, one_off_tax_percent=0)
    await _insert_line(session, payslip, "bonus", 1, one_off_tax_percent=100)

  @pytest.mark.parametrize(
    ("item_type", "amount", "columns"),
    [
      pytest.param("bonus", 2500, {"one_off_tax_percent": Decimal("100.01")}, id="above 100"),
      pytest.param("bonus", 2500, {"one_off_tax_percent": -1}, id="below 0"),
      pytest.param("bonus", 0, {}, id="a zero amount"),
      pytest.param("bonus", -2500, {}, id="a negative amount"),
      pytest.param("bonus", 2500, {"is_taxable": False}, id="a non-taxable row"),
      pytest.param("bonus", 2500, {"is_gross_deduction": True}, id="a gross deduction"),
      pytest.param("bonus", 2500, {"is_net_deduction": True}, id="a net deduction"),
      pytest.param("benefit_car", 2500, {}, id="a benefit"),
      pytest.param("overtime", 2500, {}, id="overtime"),
      pytest.param("monthly_salary", 30000, {}, id="the monthly salary"),
    ],
  )
  async def test_rejects_a_percentage_on(self, session: AsyncSession, item_type: str, amount: int, columns: dict[str, Any]) -> None:
    payslip = await _seed_payslip(session)
    async with refused(session) as refusal:
      await _insert_line(session, payslip, item_type, amount, **{"one_off_tax_percent": 30, **columns})
    assert (refusal.sqlstate, refusal.constraint) == ("23514", ONE_OFF_CHECK)


class TestCalculationSource:
  async def test_is_validated_and_accepts_null_or_vacation_compensation_only(self, session: AsyncSession) -> None:
    definition, validated = await constraint_definition(session, "salary_line_items", SOURCE_CHECK)
    assert "vacation_compensation" in definition
    assert validated
    payslip = await _seed_payslip(session)
    await _insert_line(session, payslip, "semesterersattning", 3600, calculation_source="vacation_compensation")
    await _insert_line(session, payslip, "semesterersattning", 3600, calculation_source=None)
    async with refused(session) as refusal:
      await _insert_line(session, payslip, "semesterersattning", 3600, calculation_source="manual")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", SOURCE_CHECK)
