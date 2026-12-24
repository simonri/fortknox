"""Port of tests/pg/salary-deviation-period.pg.test.ts (20260918120000_salary_deviation_period.sql): the company default
is a closed enum with 'same_month' as the default, and a run's window is either absent on both bounds or present and
ordered on both, at most 62 days."""

from datetime import date
from uuid import UUID

import pytest
from api.tests.fixtures.payroll import insert_row, insert_salary_run
from api.tests.fixtures.pg import Seeded, constraint_definition, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENUM_CHECK = "company_settings_salary_deviation_period_check"
UPDATE = "UPDATE company_settings SET salary_deviation_period = :v WHERE company_id = :c"


async def _insert_run(session: AsyncSession, s: Seeded, month: int, start: date | None, end: date | None) -> UUID:
  return await insert_salary_run(
    session,
    s.company_id,
    s.user_id,
    period_month=month,
    payment_date=date(2026, month, 25),
    deviation_period_start=start,
    deviation_period_end=end,
  )


async def _expect_refused(session: AsyncSession, s: Seeded, month: int, start: date | None, end: date | None) -> None:
  async with refused(session) as refusal:
    await _insert_run(session, s, month, start, end)
  assert refusal.sqlstate == "23514"
  assert "deviation" in (refusal.constraint or "")


class TestCompanyDefault:
  async def test_defaults_to_same_month_and_is_a_closed_enum(self, session: AsyncSession) -> None:
    assert "previous_month" in (await constraint_definition(session, "company_settings", ENUM_CHECK))[0]
    company_id = (await seed_company(session)).company_id
    await insert_row(session, "company_settings", {"company_id": company_id})
    assert await scalar(session, "SELECT salary_deviation_period FROM company_settings WHERE company_id = :c", c=company_id) == "same_month"

    await session.execute(text(UPDATE), {"v": "previous_month", "c": company_id})
    async with refused(session) as refusal:
      await session.execute(text(UPDATE), {"v": "fortnightly", "c": company_id})
    assert (refusal.sqlstate, refusal.constraint) == ("23514", ENUM_CHECK)


class TestRunWindow:
  async def test_accepts_no_window_and_a_complete_ordered_window(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _insert_run(session, s, 8, None, None)
    await _insert_run(session, s, 9, date(2026, 8, 1), date(2026, 8, 31))

  async def test_rejects_one_bound_without_the_other(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _expect_refused(session, s, 9, date(2026, 8, 1), None)
    await _expect_refused(session, s, 9, None, date(2026, 8, 31))

  async def test_rejects_an_inverted_window(self, session: AsyncSession) -> None:
    await _expect_refused(session, await seed_company(session), 9, date(2026, 8, 31), date(2026, 8, 1))

  async def test_caps_the_window_at_two_months_62_days_inclusive_same_as_the_application(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _insert_run(session, s, 9, date(2026, 7, 1), date(2026, 8, 31))
    await _expect_refused(session, s, 10, date(2026, 6, 30), date(2026, 8, 31))
