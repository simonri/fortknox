"""Port of src/lib/import/__tests__/fiscal-period-start-day.pg.test.ts (ported early, ahead of import_export.api.06,
by the bookkeeping gate): enforce_first_of_month_for_subsequent_periods only blocks a mid-month period_start when a
strictly earlier period exists, so a company's chronologically first fiscal year (förlängt första räkenskapsår) can
still be imported after a later period was created.

seed_company creates a 2026-01-01..2026-12-31 period; the per-company no_overlapping_fiscal_periods constraint means
every period inserted here avoids overlapping that year.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_MID_MONTH = "Non-first fiscal period must start on the 1st of a month"


async def _insert_period(session: AsyncSession, company_id: UUID, name: str, start: str, end: str) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO fiscal_periods (company_id, name, period_start, period_end, is_closed, opening_balances_set)
        VALUES (:c, :name, CAST(CAST(:start AS text) AS date), CAST(CAST(:end AS text) AS date), false, false)
        RETURNING id
      """),
      {"c": company_id, "name": name, "start": start, "end": end},
    )
  ).scalar_one()


class TestSubsequentPeriodStartDay:
  async def test_allows_a_mid_month_start_when_no_earlier_period_exists(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    assert await _insert_period(session, seeded.company_id, "Räkenskapsår 2024/2025", "2024-06-15", "2025-12-31")

  async def test_allows_importing_an_earlier_mid_month_period_after_a_later_day_1_period_exists(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _insert_period(session, seeded.company_id, "Räkenskapsår 2025", "2025-01-01", "2025-12-31")
    assert await _insert_period(session, seeded.company_id, "Räkenskapsår 2023/2024", "2023-06-15", "2024-12-31")

  async def test_still_rejects_mid_month_start_when_a_strictly_earlier_period_already_exists(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _insert_period(session, seeded.company_id, "Räkenskapsår 2024", "2024-01-01", "2024-12-31")
    async with refused(session, _MID_MONTH):
      await _insert_period(session, seeded.company_id, "Räkenskapsår 2025 (bad)", "2025-06-15", "2025-12-31")

  async def test_still_rejects_changing_a_subsequent_period_to_a_mid_month_start(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _insert_period(session, seeded.company_id, "Räkenskapsår 2024", "2024-01-01", "2024-12-31")
    period = await _insert_period(session, seeded.company_id, "Räkenskapsår 2025", "2025-01-01", "2025-12-31")
    async with refused(session, _MID_MONTH):
      await session.execute(text("UPDATE fiscal_periods SET period_start = '2025-06-15' WHERE id = :id"), {"id": period})
