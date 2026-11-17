"""Port of tests/pg/journal-entry-no-doc-required.pg.test.ts (migration 20260527170100_journal_entry_no_doc_required):
the sidecar table takes an exemption and reads it back, its primary key blocks a duplicate, the reason is capped at
200 characters, the row cascades away with its journal entry, and another company never sees it.

Accounted's RLS read isolation runs inside api.companies.scoping.company_scope, the CompanyScoped hook that replaces
RLS (PLAN 4.2)."""

from uuid import UUID

import pytest
from api.common.db import sanctioned
from api.companies.scoping import company_scope
from api.models.bookkeeping import JournalEntryNoDocRequired
from api.tests.fixtures.pg import insert_company_member, insert_draft_journal_entry, insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_exemption(session: AsyncSession, entry_id: UUID, company_id: UUID, user_id: UUID, reason: str | None = None) -> None:
  await session.execute(
    text("INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id, reason) VALUES (:je, :c, :u, :r)"),
    {"je": entry_id, "c": company_id, "u": user_id, "r": reason},
  )


async def exemptions(session: AsyncSession, entry_id: UUID) -> list[str | None]:
  rows = await session.execute(text("SELECT reason FROM journal_entry_no_doc_required WHERE journal_entry_id = :je"), {"je": entry_id})
  return list(rows.scalars())


class TestJournalEntryNoDocRequired:
  async def test_inserts_and_reads_back_an_exemption_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, s)
    await insert_exemption(session, entry_id, s.company_id, s.user_id, "Bankavgift")
    assert await exemptions(session, entry_id) == ["Bankavgift"]

  async def test_pk_on_journal_entry_id_blocks_duplicate_exemptions(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, s)
    await insert_exemption(session, entry_id, s.company_id, s.user_id)
    async with refused(session, "duplicate key|already exists"):
      await insert_exemption(session, entry_id, s.company_id, s.user_id)

  async def test_caps_reason_at_200_chars(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, s)
    async with refused(session, "(?i)check constraint|violates check"):
      await insert_exemption(session, entry_id, s.company_id, s.user_id, "x" * 201)

  async def test_cascades_on_delete_when_the_journal_entry_is_removed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, s)
    await insert_exemption(session, entry_id, s.company_id, s.user_id)

    # enforce_journal_entry_immutability blocks DELETE unconditionally; the delete_last_voucher RPC sets
    # gnubok.allow_delete before deleting. The test mirrors that so the cascade can fire.
    async with sanctioned(session, "gnubok.allow_delete"):
      await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": entry_id})

    count = (await session.execute(text("SELECT count(*) FROM journal_entry_no_doc_required WHERE journal_entry_id = :je"), {"je": entry_id})).scalar_one()
    assert count == 0

  async def test_rls_hides_exemptions_from_users_in_other_companies(self, session: AsyncSession) -> None:
    # Company A: owner u1, with one exempted entry.
    a = await seed_company(session)
    entry_a = await insert_draft_journal_entry(session, a)
    await insert_exemption(session, entry_a, a.company_id, a.user_id)

    # Company B: owner u2, no overlap with A.
    u2 = await insert_user(session)
    b = await seed_company(session)
    await insert_company_member(session, b.company_id, u2, "owner")

    async with company_scope(session, u2, b.company_id):
      visible = list((await session.execute(select(JournalEntryNoDocRequired.journal_entry_id))).scalars())
    assert entry_a not in visible
