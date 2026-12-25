"""Port of src/extensions/general/skatteverket/__tests__/skattekonto-transactions.pg.test.ts: a company's skattekonto rows
stay with it, (company_id, dedup_key) is unique for the sync's UPSERT, and an ignored row never carries a verifikat.

RLS for a session is the CompanyScoped hook for reads, updates and deletes and the kept aa_enforce_company_writer_role
trigger for writes into another company (PLAN 4.2).
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.tax import SkattekontoTransaction
from api.tests.fixtures.pg import insert_company_member, insert_draft_journal_entry, insert_user, refused, scalar, seed_company, step
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IS_IGNORED = "SELECT is_ignored FROM skattekonto_transactions WHERE id = :id"
IGNORE = text("UPDATE skattekonto_transactions SET is_ignored = true WHERE id = :id")
LINK = text("UPDATE skattekonto_transactions SET journal_entry_id = :e WHERE id = :id")
INSERT = text("""
  INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status)
  VALUES (:id, :c, :key, :day, 'Test transaction', -1000, 'booked')
""")


async def insert_row(session: AsyncSession, company_id: UUID, dedup_key: str) -> UUID:
  row_id = uuid4()
  await session.execute(INSERT, {"id": row_id, "c": company_id, "key": dedup_key, "day": date(2026, 4, 15)})
  return row_id


async def set_ignored(session: AsyncSession, row_id: UUID, ignored: bool) -> int:
  result = await session.execute(
    update(SkattekontoTransaction).where(SkattekontoTransaction.id == row_id).values(is_ignored=ignored).execution_options(synchronize_session=False)
  )
  return result.rowcount  # type: ignore[attr-defined]


class TestTenantIsolation:
  async def test_a_user_only_sees_rows_for_their_own_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await insert_row(session, a.company_id, "id:111")
    await insert_row(session, b.company_id, "id:222")
    async with company_scope(session, a.user_id, a.company_id):
      rows = (await session.execute(select(SkattekontoTransaction.company_id, SkattekontoTransaction.dedup_key))).all()
    assert [tuple(row) for row in rows] == [(a.company_id, "id:111")]

  async def test_an_update_cannot_move_a_row_to_another_tenant(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    row_id = await insert_row(session, a.company_id, "id:333")
    async with company_scope(session, a.user_id, a.company_id):
      async with refused(session, "row-level security") as refusal:
        await session.execute(text("UPDATE skattekonto_transactions SET company_id = :b WHERE id = :id"), {"b": b.company_id, "id": row_id})
    assert refusal.sqlstate == "42501"

  async def test_a_member_inserts_into_their_own_company_only_and_a_viewer_not_at_all(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    viewer = await insert_user(session)
    await insert_company_member(session, a.company_id, viewer, "viewer")
    async with company_scope(session, a.user_id, a.company_id):
      assert await insert_row(session, a.company_id, "id:334")
      async with refused(session, "row-level security"):
        await insert_row(session, b.company_id, "id:335")
    async with company_scope(session, viewer, a.company_id):
      async with refused(session, "row-level security"):
        await insert_row(session, a.company_id, "id:336")

  async def test_a_delete_reaches_only_the_companys_own_rows(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await insert_row(session, a.company_id, "id:337")
    other = await insert_row(session, b.company_id, "id:338")
    async with company_scope(session, a.user_id, a.company_id):
      await session.execute(delete(SkattekontoTransaction).execution_options(synchronize_session=False))
    left = "SELECT array_agg(id) FROM skattekonto_transactions WHERE company_id IN (:a, :b)"
    assert await scalar(session, left, a=a.company_id, b=b.company_id) == [other]

  async def test_enforces_unique_company_id_dedup_key_for_upsert_idempotency(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    await insert_row(session, a.company_id, "id:444")
    async with refused(session, "skattekonto_transactions_company_id_dedup_key_key"):
      await insert_row(session, a.company_id, "id:444")

  async def test_allows_the_same_dedup_key_in_a_different_tenant(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await insert_row(session, a.company_id, "id:555")
    assert await insert_row(session, b.company_id, "id:555")


class TestIsIgnored:
  CHECK = "skattekonto_transactions_is_ignored_no_journal_entry"

  async def test_defaults_to_false_and_can_be_toggled_on_an_unbooked_row_by_a_company_member(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    row_id = await insert_row(session, a.company_id, "id:666")
    assert await scalar(session, IS_IGNORED, id=row_id) is False
    async with company_scope(session, a.user_id, a.company_id):
      for ignored in (True, False):
        assert await set_ignored(session, row_id, ignored) == 1
        assert await scalar(session, IS_IGNORED, id=row_id) is ignored

  async def test_keeps_a_non_member_from_ignoring_another_companys_row(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    row_id = await insert_row(session, a.company_id, "id:999")
    async with company_scope(session, b.user_id, b.company_id):
      assert await set_ignored(session, row_id, True) == 0
    assert await scalar(session, IS_IGNORED, id=row_id) is False

  async def test_check_blocks_ignoring_a_row_that_has_a_journal_entry_id(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    row_id = await insert_row(session, a.company_id, "id:777")
    entry_id = await insert_draft_journal_entry(session, a)
    await step(session, LINK, {"e": entry_id, "id": row_id})
    async with refused(session, self.CHECK):
      await session.execute(IGNORE, {"id": row_id})

  async def test_check_blocks_booking_an_ignored_row(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    row_id = await insert_row(session, a.company_id, "id:888")
    await step(session, IGNORE, {"id": row_id})
    entry_id = await insert_draft_journal_entry(session, a)
    async with refused(session, self.CHECK):
      await session.execute(LINK, {"e": entry_id, "id": row_id})
