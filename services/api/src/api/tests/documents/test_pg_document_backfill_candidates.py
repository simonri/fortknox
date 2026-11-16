"""Port of tests/pg/document-backfill-candidates.pg.test.ts, against api.documents.repository's ports of
document_backfill_candidates and document_retry_candidates.

They hand the read backfill only rows its stamp can land on: unread, not a structured archive, not on an entry in a
closed or locked period (enforce_period_lock_documents refuses the update), not the archived source of a migration
reset. Before them, a refused row stayed the newest unread and was read again every run.

Not here: "is for the service role only" (EXECUTE grants; no roles or grants under PLAN 4.1 step 4, and the ports are
Python functions only the crons call).
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.documents.repository import document_backfill_candidates, document_retry_candidates
from api.tests.fixtures.pg import Seeded, insert_company, insert_posted_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FUTURE = datetime.now(UTC) + timedelta(days=1)  # ours sort first, whatever else the database holds
PAST = datetime(2000, 1, 1, tzinfo=UTC)  # gated rows retry oldest stamp first: ours lead that list too


async def insert_document(
  session: AsyncSession,
  s: Seeded,
  *,
  mime: str = "application/pdf",
  entry_id: UUID | None = None,
  read_at: datetime | None = None,
  read_error: str | None = None,
) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source,
         journal_entry_id, pages_read_at, read_error, created_at)
      VALUES (:id, :u, :c, 'underlag.pdf', :mime, 1024, :path, :sha, 'file_upload', :je, :read_at, :read_error, :created_at)
    """),
    {
      "id": document_id,
      "u": s.user_id,
      "c": s.company_id,
      "mime": mime,
      "path": f"documents/{s.company_id}/{document_id}.pdf",
      "sha": uuid4().hex.ljust(64, "0"),
      "je": entry_id,
      "read_at": read_at,
      "read_error": read_error,
      "created_at": FUTURE,
    },
  )
  return document_id


@pytest_asyncio.fixture
async def ids(session: AsyncSession) -> dict[str, UUID]:
  ids: dict[str, UUID] = {}
  open_ = await seed_company(session)
  ids["unread"] = await insert_document(session, open_)
  ids["json"] = await insert_document(session, open_, mime="application/json")
  ids["read"] = await insert_document(session, open_, read_at=datetime.now(UTC))
  open_entry = await insert_posted_journal_entry(session, open_, voucher_number=1)
  ids["on_open_entry"] = await insert_document(session, open_, entry_id=open_entry)

  locked = await seed_company(session)
  locked_entry = await insert_posted_journal_entry(session, locked, voucher_number=1)
  ids["on_locked_entry"] = await insert_document(session, locked, entry_id=locked_entry)
  ids["gated_on_locked_entry"] = await insert_document(session, locked, entry_id=locked_entry, read_at=PAST, read_error="ai_gated")
  ids["gated_on_open_entry"] = await insert_document(session, open_, entry_id=open_entry, read_at=PAST, read_error="ai_gated")
  ids["read_fine"] = await insert_document(session, open_, read_at=PAST)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": locked.fiscal_period_id})

  source = await seed_company(session)
  ids["reset_source"] = await insert_document(session, source)
  replacement = await insert_company(session, source.user_id)
  await session.execute(
    text("""
      INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
      VALUES (:s, :r, 'owner confirmed archive and replace for the test', '{}', '{}')
    """),
    {"s": source.company_id, "r": replacement},
  )
  return ids


async def candidates(session: AsyncSession) -> set[str]:
  fetched = await document_backfill_candidates(session, 500)
  assert fetched.error is None
  return {r["id"] for r in fetched.rows}


class TestDocumentBackfillAndRetryCandidates:
  async def test_returns_unread_documents_on_an_open_entry_or_none(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    got = await candidates(session)
    assert str(ids["unread"]) in got
    assert str(ids["on_open_entry"]) in got

  async def test_leaves_out_what_is_read_what_is_never_read_and_what_the_stamp_could_not_land_on(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    got = await candidates(session)
    for name in ("read", "json", "on_locked_entry", "reset_source"):
      assert str(ids[name]) not in got, name

  async def test_agrees_with_the_trigger_the_stamp_on_a_locked_period_document_is_refused(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    async with refused(session, "locked/closed fiscal period"):
      await session.execute(text("UPDATE document_attachments SET pages_read_at = now() WHERE id = :id"), {"id": ids["on_locked_entry"]})

  async def test_retries_gated_documents_it_can_stamp_never_one_on_a_locked_period(self, session: AsyncSession, ids: dict[str, UUID]) -> None:
    fetched = await document_retry_candidates(session, ["ai_gated", "partial:ai_gated"], 500)
    assert fetched.error is None
    got = {r["id"] for r in fetched.rows}
    assert str(ids["gated_on_open_entry"]) in got
    assert str(ids["gated_on_locked_entry"]) not in got
    assert str(ids["read_fine"]) not in got
