"""Port of tests/pg/underlag-attach-period-lock.pg.test.ts: enforce_period_lock_documents guards the LINK of an
underlag to a verifikat in a closed or locked period, not the archiving of the document."""

import pytest
from api.tests.fixtures.pg import Seeded, insert_document, insert_posted_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PERIOD_LOCK_ERROR = r"(?i)locked/closed fiscal period"


async def _close(session: AsyncSession, seeded: Seeded) -> None:
  await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": seeded.fiscal_period_id})


async def _lock(session: AsyncSession, seeded: Seeded) -> None:
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": seeded.fiscal_period_id})


class TestAttachingUnderlagAcrossAPeriodLock:
  async def test_allows_attaching_to_a_verifikat_in_an_open_period(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    assert await insert_document(session, seeded, entry_id)

  async def test_rejects_attaching_to_a_verifikat_in_a_closed_period(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await _close(session, seeded)
    async with refused(session, PERIOD_LOCK_ERROR):
      await insert_document(session, seeded, entry_id)

  async def test_rejects_attaching_to_a_verifikat_in_a_locked_period(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await _lock(session, seeded)
    async with refused(session, PERIOD_LOCK_ERROR):
      await insert_document(session, seeded, entry_id)

  async def test_still_archives_an_unlinked_document_in_a_closed_period(self, session: AsyncSession) -> None:
    """The lock guards the link."""
    seeded = await seed_company(session)
    await _close(session, seeded)
    assert await insert_document(session, seeded, None)

  async def test_rejects_linking_an_already_archived_document_into_a_locked_period(self, session: AsyncSession) -> None:
    """The UPDATE path matters as much as the INSERT: linking moves an existing inbox document onto a verifikat."""
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    document_id = await insert_document(session, seeded, None)
    await _lock(session, seeded)
    async with refused(session, PERIOD_LOCK_ERROR):
      await session.execute(text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :id"), {"je": entry_id, "id": document_id})
