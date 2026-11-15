"""Port of src/lib/supabase/__tests__/rls.pg.test.ts: tenant isolation on journal_entries.

Accounted's RLS gave a signed-in user only their own company's rows. Fortknox has no RLS (PLAN 4.1 step 4); tenancy's
CompanyScoped hook (PLAN 4.2) does it for ORM reads, so the case is needs_stub on api.companies.scoping.company_scope
and keeps its expected values.
"""

import pytest
from api.companies.scoping import company_scope
from api.models.bookkeeping import JournalEntry
from api.tests.fixtures.pg import insert_draft_journal_entry, seed_company
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.mark.needs_stub("api.companies.scoping.company_scope")
async def test_returns_only_the_authenticated_users_company_rows(session: AsyncSession) -> None:
  a = await seed_company(session)
  b = await seed_company(session)
  entry_a = await insert_draft_journal_entry(session, a)
  await insert_draft_journal_entry(session, b)

  async with company_scope(session, a.user_id, a.company_id):
    rows = (await session.execute(select(JournalEntry.id, JournalEntry.company_id))).all()

  assert len(rows) == 1
  assert rows[0][0] == entry_a
  assert rows[0][1] == a.company_id
