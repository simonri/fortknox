"""Port of tests/pg/fortnox-terms-backfill-progress.pg.test.ts: the crm#1245 backfill cron's per-company cursor
(migration 20261026230300), run against the kept table.

Dropped under PLAN 4.1 step 4 (no RLS, roles or grants in Fortknox): 'has RLS on with no policies and no grant to
members'. Only the cron writes the table and no route reads it.
"""

from typing import Any

import pytest
from api.tests.fixtures.pg import insert_company, insert_user, refused, scalar, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


class TestFortnoxTermsBackfillProgress:
  async def test_accepts_only_the_outcomes_the_cron_writes(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await run(session, "INSERT INTO fortnox_terms_backfill_progress (company_id, outcome) VALUES (:c, 'done')", c=company_id)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE fortnox_terms_backfill_progress SET outcome = 'maybe' WHERE company_id = :c"), {"c": company_id})
    assert refusal.sqlstate == "23514"

  async def test_goes_with_its_company(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await run(session, "INSERT INTO fortnox_terms_backfill_progress (company_id) VALUES (:c)", c=company_id)
    await run(session, "DELETE FROM companies WHERE id = :c", c=company_id)
    assert await scalar(session, "SELECT count(*)::int FROM fortnox_terms_backfill_progress WHERE company_id = :c", c=company_id) == 0
