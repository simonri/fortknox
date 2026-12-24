"""Port of src/lib/salary/__tests__/scheduled-day-hours.test.ts (12 cases, the 5 schedules of it.each included).

An absence or worked day without stated hours is one scheduled day of that employee, hours_per_week / workdays_per_week,
from every door: one unpaid day of a 40 000 kr salary on 40 h over 4 days is 2 308,14 kr, and the old 8 h default at the
doors took 1 846,51 kr off it. The TS's fake database is real rows here.
"""

from typing import Any
from uuid import UUID

import pytest
from api.common.api_schemas.salary import BatchUpsertWorkedDaysSchema, UpsertAbsenceDaySchema, UpsertWorkedDaySchema
from api.common.zod import OMIT
from api.models.user import User
from api.salary.absence import upsert_absence_day, upsert_absence_range
from api.salary.derive_absence_line_items import derive_absence_line_items
from api.salary.work_schedule import daily_divisor, scheduled_hours_per_day
from api.salary.worked_days import replace_worked_day
from api.tests.salary.conftest import insert_employee
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SHORT_WEEK = {"hours_per_week": 40, "workdays_per_week": 4}
CONFIG = {"sjuklonRate": 0.8, "karensavdragFactor": 0.2, "maxKarensavdragPerYear": 10, "prisbasbelopp": 59200}


async def anna(session: AsyncSession, company: UUID, user: User, schedule: dict[str, float]) -> str:
  return str(await insert_employee(session, company, user.id, salary_type="monthly", monthly_salary=40000, **schedule))


async def stored_hours(session: AsyncSession, table: str, employee_id: str) -> float:
  return float((await session.execute(text(f"SELECT hours FROM {table} WHERE employee_id = :e"), {"e": employee_id})).scalar_one())


def unpaid_day(hours: float) -> dict[str, Any]:
  return derive_absence_line_items(
    monthly_salary=40000,
    payroll_config=CONFIG,
    period_days=[{"absence_date": "2026-09-07", "absence_type": "unpaid_leave", "hours": hours}],
    lookback_sick_dates=[],
    vab_days_ytd=0,
    parental_days_pregnancy_ytd=0,
    hours_per_day=scheduled_hours_per_day(40, 4),
    daily_divisor=daily_divisor(4),
    hours_per_week=40,
    workdays_per_week=4,
    period_start="2026-09-01",
    period_end="2026-09-30",
  )["lineItems"][0]


class TestADayWithoutStatedHours:
  @pytest.mark.asyncio
  @pytest.mark.parametrize(
    ("schedule", "hours"),
    [
      ({"hours_per_week": 40, "workdays_per_week": 5}, 8),
      (SHORT_WEEK, 10),
      ({"hours_per_week": 20, "workdays_per_week": 5}, 4),
      ({"hours_per_week": 37.5, "workdays_per_week": 5}, 7.5),
      # Rounded up: 13.33 h would weigh 0.99975 of a day.
      ({"hours_per_week": 40, "workdays_per_week": 3}, 13.34),
    ],
  )
  async def test_is_one_scheduled_day_through_the_range_door(
    self, session: AsyncSession, user: User, company: UUID, schedule: dict[str, float], hours: float
  ) -> None:
    employee_id = await anna(session, company, user, schedule)
    result = await upsert_absence_range(session, company_id=company, employee_id=employee_id, from_="2026-09-07", to="2026-09-07", absence_type="unpaid_leave")
    assert result["ok"] is True, result
    assert await stored_hours(session, "salary_absence_days", employee_id) == hours

  @pytest.mark.asyncio
  async def test_states_the_same_hours_in_the_dry_run_the_caller_approves(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee_id = await anna(session, company, user, SHORT_WEEK)
    result = await upsert_absence_range(
      session, company_id=company, employee_id=employee_id, from_="2026-09-07", to="2026-09-08", absence_type="sick", dry_run=True
    )
    assert result["ok"] is True, result
    assert result["data"]["hours_per_day"] == 10
    assert [day["hours"] for day in result["data"]["days"]] == [10, 10]

  @pytest.mark.asyncio
  async def test_keeps_stated_hours_the_schedule_only_fills_a_gap(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee_id = await anna(session, company, user, SHORT_WEEK)
    await upsert_absence_range(session, company_id=company, employee_id=employee_id, from_="2026-09-07", to="2026-09-07", absence_type="sick", hours_per_day=3)
    assert await stored_hours(session, "salary_absence_days", employee_id) == 3

  @pytest.mark.asyncio
  async def test_is_one_scheduled_day_through_the_single_day_door(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee_id = await anna(session, company, user, SHORT_WEEK)
    await upsert_absence_day(session, company_id=company, employee_id=employee_id, day={"absence_date": "2026-09-07", "absence_type": "sick"})
    assert await stored_hours(session, "salary_absence_days", employee_id) == 10

  @pytest.mark.asyncio
  async def test_is_one_scheduled_day_through_the_worked_day_door(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee_id = await anna(session, company, user, SHORT_WEEK)
    await replace_worked_day(session, company_id=company, employee_id=employee_id, day={"work_date": "2026-09-07"})
    assert await stored_hours(session, "salary_worked_days", employee_id) == 10

  def test_takes_the_full_day_off_the_pay(self) -> None:
    line = unpaid_day(10)
    assert (line["amount"], line["quantity"]) == (-2308.14, 1)


class TestTheSchemasDoNotDecideTheLengthOfADay:
  def test_leaves_absence_hours_out_when_the_caller_did(self) -> None:
    assert UpsertAbsenceDaySchema.model_validate({"absence_date": "2026-09-07", "absence_type": "sick"}).hours is OMIT

  def test_leaves_worked_hours_out_when_the_caller_did(self) -> None:
    assert UpsertWorkedDaySchema.model_validate({"work_date": "2026-09-07"}).hours is OMIT
    assert BatchUpsertWorkedDaysSchema.model_validate({"dates": ["2026-09-07"]}).hours is OMIT
