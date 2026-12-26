"""The framework of a year and of a day (src/lib/bokslut/__tests__/framework-for-year.test.ts), read from real rows.

companies.accounting_framework holds the LATEST year's framework. A company that elected K3 for its next year still reports the open
current year under K2, and every K3 year-end step (deferred tax, the fund, the transition, the K3 checklist) must read that year's own
framework."""

from datetime import date
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies.accounting_framework import framework_on_date, resolve_accounting_framework
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def k3_company(session: AsyncSession, user: User) -> UUID:
  """A company whose latest framework is K3, without fiscal years."""
  company_id = await make_company(session, user)
  await session.execute(text("UPDATE companies SET accounting_framework = 'k3' WHERE id = :c"), {"c": company_id})
  return company_id


async def add_year(session: AsyncSession, user: User, company_id: UUID, year: int, framework: str | None) -> UUID:
  period_id = await insert_fiscal_period(session, user.id, company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))
  await session.execute(text("DELETE FROM fiscal_period_frameworks WHERE fiscal_period_id = :p"), {"p": period_id})
  if framework:
    await session.execute(
      text("INSERT INTO fiscal_period_frameworks (company_id, fiscal_period_id, framework, source) VALUES (:c, :p, :f, 'company_default')"),
      {"c": company_id, "p": period_id, "f": framework},
    )
  return period_id


class TestFrameworkForYear:
  async def test_reads_the_years_own_framework_not_the_companys_latest(self, session: AsyncSession, user: User, k3_company: UUID) -> None:
    period_id = await add_year(session, user, k3_company, 2026, "k2")
    assert await resolve_accounting_framework(session, k3_company, period_id) == "k2"

  async def test_reads_the_company_setting_for_a_year_without_a_row(self, session: AsyncSession, user: User, k3_company: UUID) -> None:
    period_id = await add_year(session, user, k3_company, 2027, None)
    assert await resolve_accounting_framework(session, k3_company, period_id) == "k3"


class TestFrameworkOnDate:
  async def test_reads_the_framework_of_the_year_the_day_falls_in(self, session: AsyncSession, user: User, k3_company: UUID) -> None:
    await add_year(session, user, k3_company, 2025, "k3")
    await add_year(session, user, k3_company, 2026, "k2")
    for day in ("2026-01-01", "2026-03-01", "2026-12-31"):
      assert await framework_on_date(session, k3_company, day) == "k2"
    # Not the framework of the year running today, which a day outside every year reads.
    for day in ("2025-01-01", "2025-12-31"):
      assert await framework_on_date(session, k3_company, day) == "k3"

  async def test_falls_back_to_the_year_running_today_for_a_day_outside_every_year(self, session: AsyncSession, k3_company: UUID) -> None:
    assert await framework_on_date(session, k3_company, "2015-03-01") == "k3"
