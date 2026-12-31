"""Port of tests/pg/arkiv-usage.pg.test.ts (arkiv phase 9e), against the Python port of arkiv_usage_add (repository.add_usage).

The meter accumulates per company, day and activity, and a member reads their own company only (the company scope, PLAN 4.1 step
4, 4.2). Not ported, as RLS/grant plumbing with no counterpart: the member UPDATE of the meter and the member EXECUTE of
arkiv_usage_add; no member path writes it, the pipeline does.
"""

from uuid import UUID

import pytest
from api.arkiv.repository import add_usage
from api.companies.scoping import company_scope
from api.models.arkiv import ArkivUsageDaily
from api.tests.fixtures.pg import insert_user, seed_company
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
class TestArkivUsageDaily:
  async def test_accumulates_is_read_by_members_only_and_rejects_an_unknown_activity(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    stranger = await insert_user(session)
    for activity, units, day in (("pages_read", 3, "2026-09-17"), ("pages_read", 4, "2026-09-17"), ("documents", 1, "2026-09-16"), ("asks", -5, "2026-09-17")):
      assert (await add_usage(session, s.company_id, activity, units, day)).error is None
    refusal = (await add_usage(session, s.company_id, "coffee", 1, "2026-09-17")).error
    assert refusal is not None
    assert "arkiv_usage_daily_activity_check" in refusal["message"]

    async def read(user_id: UUID) -> list[tuple[str, str, int]]:
      async with company_scope(session, user_id, s.company_id):
        found = await session.execute(
          select(ArkivUsageDaily.day, ArkivUsageDaily.activity, ArkivUsageDaily.units)
          .where(ArkivUsageDaily.company_id == s.company_id)
          .order_by(ArkivUsageDaily.day, ArkivUsageDaily.activity)
        )
        return [(day.isoformat(), str(activity), units) for day, activity, units in found]

    assert await read(s.user_id) == [("2026-09-16", "documents", 1), ("2026-09-17", "asks", 0), ("2026-09-17", "pages_read", 7)]
    assert await read(stranger) == []
