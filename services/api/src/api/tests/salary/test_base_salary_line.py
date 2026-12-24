"""Port of src/lib/salary/__tests__/base-salary-line.test.ts (8 cases). The queued client is a real draft row; the order
of the writes shows in what a failed one leaves behind."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.salary.base_salary_line import refresh_run_employee_salary_type, run_monthly_salary_for
from api.salary.line_item_roles import base_salary_line_type
from api.salary.rows import db_message
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_run, insert_run_employee, refuse, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

HOURLY: dict[str, Any] = {"salary_type": "hourly", "monthly_salary": 0, "amount": 4000, "quantity": 20, "unit_price": 200}


class TestBaseSalaryLineType:
  def test_maps_the_pay_type_to_its_display_line(self) -> None:
    assert base_salary_line_type("monthly") == "monthly_salary"
    assert base_salary_line_type("hourly") == "hourly_salary"


class TestRunMonthlySalaryFor:
  """crm#1337."""

  def test_is_the_employees_monthly_salary_for_monthly_pay(self) -> None:
    assert run_monthly_salary_for({"salary_type": "monthly", "monthly_salary": 32000}) == 32000
    assert run_monthly_salary_for({"salary_type": "monthly", "monthly_salary": None}) == 0

  def test_is_0_for_hourly_pay_whatever_monthly_figure_is_left_on_the_employee(self) -> None:
    assert run_monthly_salary_for({"salary_type": "hourly", "monthly_salary": 28000}) == 0
    assert run_monthly_salary_for({"salary_type": "hourly", "monthly_salary": None}) == 0


@pytest_asyncio.fixture
async def sre(session: AsyncSession, company: UUID, user: User) -> UUID:
  run_id = await insert_run(session, company, user.id)
  return await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id))


async def lines(session: AsyncSession, sre: UUID) -> list[tuple[Any, ...]]:
  result = await session.execute(
    text(
      "SELECT item_type, description, quantity, unit_price, amount, account_number FROM salary_line_items WHERE salary_run_employee_id = :s ORDER BY item_type"
    ),
    {"s": sre},
  )
  return [tuple(r) for r in result]


async def snapshot(session: AsyncSession, sre: UUID) -> tuple[str, Any]:
  stored = await row(session, "salary_run_employees", sre)
  return stored["salary_type"], stored["monthly_salary"]


NEW_LINE = ("hourly_salary", "Timlön", 20, 200, 4000, None)


@pytest.mark.asyncio
class TestRefreshRunEmployeeSalaryType:
  async def refresh(self, session: AsyncSession, company: UUID, sre: UUID, **overrides: Any) -> Any:
    return await refresh_run_employee_salary_type(session, company_id=company, salary_run_employee_id=str(sre), **{**HOURLY, **overrides})

  async def test_swaps_the_base_line_and_rewrites_the_snapshot(self, session: AsyncSession, company: UUID, sre: UUID) -> None:
    await insert_line_item(session, company, sre, item_type="monthly_salary", description="Grundlön", amount=30000)
    assert await self.refresh(session, company, sre) is None
    # The default account is resolved at booking, never cached; the row's monthly salary goes with the pay type.
    assert await lines(session, sre) == [NEW_LINE]
    assert await snapshot(session, sre) == ("hourly", 0)

  async def test_writes_the_employees_monthly_salary_with_a_switch_to_monthly_pay(self, session: AsyncSession, company: UUID, sre: UUID) -> None:
    await insert_line_item(session, company, sre, item_type="hourly_salary", description="Timlön", amount=1)
    switched = await self.refresh(session, company, sre, salary_type="monthly", monthly_salary=32000, amount=0, quantity=None, unit_price=None)
    assert switched is None
    assert await lines(session, sre) == [("monthly_salary", "Grundlön", None, None, 0, None)]
    assert await snapshot(session, sre) == ("monthly", 32000)

  async def test_does_not_insert_a_second_new_line_when_a_retry_finds_one(self, session: AsyncSession, company: UUID, sre: UUID) -> None:
    await insert_line_item(session, company, sre, item_type="hourly_salary", description="Kvar", amount=7)
    await insert_line_item(session, company, sre, item_type="monthly_salary", description="Grundlön", amount=30000)
    assert await self.refresh(session, company, sre) is None
    assert [line[:2] for line in await lines(session, sre)] == [("hourly_salary", "Kvar")]
    assert (await snapshot(session, sre))[0] == "hourly"

  async def test_keeps_the_old_line_and_the_old_snapshot_when_the_insert_fails(self, session: AsyncSession, company: UUID, sre: UUID) -> None:
    await insert_line_item(session, company, sre, item_type="monthly_salary", description="Grundlön", amount=30000)
    await refuse(session, "salary_line_items", "BEFORE INSERT")
    assert db_message(await self.refresh(session, company, sre)) == "boom"
    assert [line[0] for line in await lines(session, sre)] == ["monthly_salary"]
    assert (await snapshot(session, sre))[0] == "monthly"

  async def test_leaves_the_snapshot_stale_when_the_delete_fails(self, session: AsyncSession, company: UUID, sre: UUID) -> None:
    await insert_line_item(session, company, sre, item_type="monthly_salary", description="Grundlön", amount=30000)
    await refuse(session, "salary_line_items", "BEFORE DELETE")
    assert db_message(await self.refresh(session, company, sre)) == "boom"
    # The new line stands, so the next call finds it and only finishes the job.
    assert [line[0] for line in await lines(session, sre)] == ["hourly_salary", "monthly_salary"]
    assert (await snapshot(session, sre))[0] == "monthly"
