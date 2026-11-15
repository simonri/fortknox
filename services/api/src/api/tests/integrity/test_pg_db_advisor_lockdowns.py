"""Port of tests/pg/db-advisor-lockdowns.pg.test.ts (the 2026-07-09 Supabase-advisor lockdowns).

Kept: the duplicate journal_entry_lines index stays dropped, and cached exchange rates can be read.

Dropped under PLAN 4.1 step 4 (the API is the only database client; there are no `anon` or `authenticated` roles,
no RLS and no Supabase storage schema): 'rejects INSERT from an authenticated user', 'has no INSERT policy and no
INSERT privilege for anon/authenticated', 'storage.objects has no receipts_public_read policy' and 'anon listing of
the receipts bucket returns nothing'. Who may write exchange_rates is decided in the API; receipts live in S3 behind
the storage proxy (api.storage), which never serves an object without a company check.
"""

from decimal import Decimal

import pytest
from api.tests.fixtures.pg import as_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestExchangeRates:
  async def test_still_lets_users_select_cached_rates(self, session: AsyncSession) -> None:
    await session.execute(
      text("""
        INSERT INTO exchange_rates (currency, rate_date, rate, observation_date)
        VALUES ('EUR', '2026-01-05', 11.42, '2026-01-05')
        ON CONFLICT (currency, rate_date) DO NOTHING
      """)
    )
    seeded = await seed_company(session)
    async with as_user(session, seeded.user_id):
      rates = list((await session.execute(text("SELECT rate FROM exchange_rates WHERE currency = 'EUR' AND rate_date = '2026-01-05'"))).scalars())
    assert len(rates) == 1
    assert abs(Decimal(rates[0]) - Decimal("11.42")) < Decimal("0.005")


class TestJournalEntryLinesDuplicateIndexDropped:
  async def test_keeps_idx_journal_entry_lines_entry_id_and_not_idx_journal_entry_lines_entry(self, session: AsyncSession) -> None:
    names = list(
      (
        await session.execute(
          text("""
            SELECT indexname FROM pg_indexes
             WHERE schemaname = 'public' AND tablename = 'journal_entry_lines'
               AND indexname IN ('idx_journal_entry_lines_entry', 'idx_journal_entry_lines_entry_id')
          """)
        )
      ).scalars()
    )
    assert "idx_journal_entry_lines_entry_id" in names
    assert "idx_journal_entry_lines_entry" not in names
