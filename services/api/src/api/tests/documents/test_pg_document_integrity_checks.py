"""Port of tests/pg/document-integrity-checks.pg.test.ts (migration 20260901130000): the WORM integrity ledger that
replaces document_attachments.last_integrity_check_at.

enforce_period_lock_documents() refuses every UPDATE of a document on an entry in a closed or locked period, so the
nightly stamp could never land there; the check moved to its own table. Both halves are pinned: the old UPDATE is
still blocked, and the same document can now be integrity-checked. The queue is api.documents.repository's port of
next_documents_for_integrity_check.

Accounted's RLS read policy is the company scope here (PLAN 4.1 step 4, 4.2). Not here, because Fortknox has no roles,
grants or RLS (PLAN 4.1 step 4): "is executable by service_role only" (EXECUTE grants), "has no INSERT/UPDATE/DELETE
policy" (pg_policy, relrowsecurity), "grants only what each role needs" (table grants) and "rejects an authenticated
INSERT" (the INSERT grant). Only the integrity cron writes the ledger, and the append-only trigger still refuses any
UPDATE, which is tested.
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.documents.repository import next_documents_for_integrity_check
from api.models.documents import DocumentIntegrityCheck
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def make_hash() -> str:
  return uuid4().hex.ljust(64, "0")


async def attach_document(session: AsyncSession, s: Seeded, journal_entry_id: UUID | None, file_name: str = "underlag.pdf") -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, journal_entry_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
      VALUES (:id, :u, :c, :je, :name, 'application/pdf', 1024, :path, :sha, 'file_upload')
    """),
    {
      "id": document_id,
      "u": s.user_id,
      "c": s.company_id,
      "je": journal_entry_id,
      "name": file_name,
      "path": f"documents/{s.company_id}/{document_id}.pdf",
      "sha": make_hash(),
    },
  )
  return document_id


async def record_check(session: AsyncSession, company_id: UUID, document_id: UUID, *, checked_at: str | None = None, result: str = "passed") -> UUID:
  sha = make_hash()
  return await scalar(
    session,
    """
    INSERT INTO document_integrity_checks (company_id, document_id, checked_at, expected_sha256, computed_sha256, storage_path, result)
    VALUES (:c, :d, COALESCE(CAST(CAST(:at AS text) AS timestamptz), now()), :sha, :sha, 'documents/x.pdf', :result)
    RETURNING id
    """,
    c=company_id,
    d=document_id,
    at=checked_at,
    sha=sha,
    result=result,
  )


async def seed_sealed_document(session: AsyncSession, seal: str) -> tuple[Seeded, UUID]:
  """Company + posted entry + anchored document, seeded open (the period-lock triggers block inserting a posted
  entry and an anchored document into a sealed period), then the period sealed."""
  s = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  document_id = await attach_document(session, s, entry_id)
  sql = (
    "UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"
    if seal == "closed"
    else "UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"
  )
  await session.execute(text(sql), {"id": s.fiscal_period_id})
  return s, document_id


def queued_row(rows: list[dict], document_id: UUID) -> list[dict]:
  return [r for r in rows if r["id"] == document_id]


class TestTheLockedPeriodWritePath:
  @pytest.mark.parametrize("seal", ["closed", "locked"])
  async def test_still_refuses_the_legacy_stamp(self, session: AsyncSession, seal: str) -> None:
    _, document_id = await seed_sealed_document(session, seal)
    async with refused(session, "locked/closed fiscal period"):
      await session.execute(text("UPDATE document_attachments SET last_integrity_check_at = now() WHERE id = :id"), {"id": document_id})

  async def test_lets_the_same_closed_period_document_be_integrity_checked(self, session: AsyncSession) -> None:
    s, document_id = await seed_sealed_document(session, "closed")
    await record_check(session, s.company_id, document_id)
    rows = (await session.execute(text("SELECT result, document_id FROM document_integrity_checks WHERE document_id = :d"), {"d": document_id})).all()
    assert [tuple(r) for r in rows] == [("passed", document_id)]

  async def test_lets_the_same_locked_period_document_be_integrity_checked(self, session: AsyncSession) -> None:
    s, document_id = await seed_sealed_document(session, "locked")
    await record_check(session, s.company_id, document_id, result="hash_mismatch")
    rows = (await session.execute(text("SELECT result FROM document_integrity_checks WHERE document_id = :d"), {"d": document_id})).scalars().all()
    assert rows == ["hash_mismatch"]

  async def test_keeps_the_sealed_document_in_the_queue_until_a_check_row_exists(self, session: AsyncSession) -> None:
    s, document_id = await seed_sealed_document(session, "closed")
    assert len(queued_row(await next_documents_for_integrity_check(session, 1000), document_id)) == 1

    await record_check(session, s.company_id, document_id)
    # Still in the queue (least-recently-checked, not check-once), now with a checked_at instead of NULL.
    row = queued_row(await next_documents_for_integrity_check(session, 1000), document_id)
    assert row and row[0]["last_checked_at"] is not None


class TestNextDocumentsForIntegrityCheckOrdering:
  async def test_returns_never_checked_documents_before_the_least_recently_checked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    never = await attach_document(session, s, None, "never.pdf")
    stale = await attach_document(session, s, None, "stale.pdf")
    fresh = await attach_document(session, s, None, "fresh.pdf")
    await record_check(session, s.company_id, stale, checked_at="2026-01-01")
    await record_check(session, s.company_id, fresh, checked_at="2026-08-31")

    ids = [r["id"] for r in await next_documents_for_integrity_check(session, 1000)]
    assert [i for i in ids if i in (never, stale, fresh)] == [never, stale, fresh]

  async def test_takes_an_unreadable_outcome_and_puts_the_document_behind_the_never_checked_and_older_ones(self, session: AsyncSession) -> None:
    """Migration 20261113041501 admits the 'unreadable' outcome."""
    s = await seed_company(session)
    never = await attach_document(session, s, None, "never.pdf")
    older = await attach_document(session, s, None, "older.pdf")
    refused_ = await attach_document(session, s, None, "refused.pdf")
    await record_check(session, s.company_id, older, checked_at="2026-01-01")
    # Storage refused it tonight: before the migration this row could not be written, and it headed the queue every night.
    await record_check(session, s.company_id, refused_, result="unreadable")

    ids = [r["id"] for r in await next_documents_for_integrity_check(session, 1000)]
    assert [i for i in ids if i in (never, older, refused_)] == [never, older, refused_]

  async def test_reads_only_the_newest_check_per_document(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    document_id = await attach_document(session, s, None)
    await record_check(session, s.company_id, document_id, checked_at="2026-01-01")
    await record_check(session, s.company_id, document_id, checked_at="2026-08-31")

    row = queued_row(await next_documents_for_integrity_check(session, 1000), document_id)
    last: datetime = row[0]["last_checked_at"]
    assert last.astimezone(UTC).date().isoformat() == "2026-08-31"

  async def test_honours_p_limit_and_clamps_it_to_a_sane_range(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for n in range(3):
      await attach_document(session, s, None, f"clamp-{n}.pdf")
    assert len(await next_documents_for_integrity_check(session, 1)) <= 1
    # 0 and negatives clamp up to 1 rather than returning nothing; the upper clamp keeps a runaway env override from
    # scanning the world.
    assert len(await next_documents_for_integrity_check(session, 0)) == 1
    assert len(await next_documents_for_integrity_check(session, -5)) == 1
    assert len(await next_documents_for_integrity_check(session, 999999)) <= 1000


class TestDocumentIntegrityChecksTable:
  async def _seed(self, session: AsyncSession) -> tuple[Seeded, UUID]:
    s = await seed_company(session)
    document_id = await attach_document(session, s, None, "rls.pdf")
    await record_check(session, s.company_id, document_id)
    return s, document_id

  async def test_lets_a_company_member_read_its_own_ledger_rows(self, session: AsyncSession) -> None:
    s, document_id = await self._seed(session)
    query = select(DocumentIntegrityCheck.document_id).where(DocumentIntegrityCheck.company_id == s.company_id)
    async with company_scope(session, s.user_id, s.company_id):
      assert (await session.execute(query)).scalars().all() == [document_id]

  async def test_hides_them_from_a_user_outside_the_company(self, session: AsyncSession) -> None:
    s, _ = await self._seed(session)
    outsider = await insert_user(session)
    query = select(DocumentIntegrityCheck.id).where(DocumentIntegrityCheck.company_id == s.company_id)
    async with company_scope(session, outsider, s.company_id):
      assert (await session.execute(query)).scalars().all() == []

  async def test_is_append_only_an_update_raises_in_this_tables_own_voice(self, session: AsyncSession) -> None:
    """Not the shared audit_log_immutable() message: "Audit log entries cannot be modified" from a table that is not
    the audit log misleads whoever reads the log, and the transactions route pattern-matches that exact string."""
    _, document_id = await self._seed(session)
    async with refused(session, "(?i)Document integrity check entries cannot be modified or deleted"):
      await session.execute(text("UPDATE document_integrity_checks SET result = 'passed' WHERE document_id = :d"), {"d": document_id})

  async def test_rejects_an_unknown_result_value(self, session: AsyncSession) -> None:
    s, document_id = await self._seed(session)
    async with refused(session, "document_integrity_checks_result_check|violates check constraint"):
      await session.execute(
        text("""
          INSERT INTO document_integrity_checks (company_id, document_id, expected_sha256, storage_path, result)
          VALUES (:c, :d, :sha, 'documents/x.pdf', 'probably_fine')
        """),
        {"c": s.company_id, "d": document_id, "sha": make_hash()},
      )

  async def test_carries_the_indexes_the_queue_and_the_tenant_read_need(self, session: AsyncSession) -> None:
    names = (
      (await session.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'document_integrity_checks'"))).scalars().all()
    )
    assert "idx_document_integrity_checks_document" in names
    assert "idx_document_integrity_checks_company" in names

  async def test_retires_the_index_that_served_the_old_queue(self, session: AsyncSession) -> None:
    names = (await session.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'document_attachments'"))).scalars().all()
    assert "idx_document_attachments_integrity_check" not in names

  async def test_keeps_the_legacy_column_itself_historical_values_are_evidence(self, session: AsyncSession) -> None:
    count = await scalar(
      session,
      """
      SELECT count(*) FROM information_schema.columns
      WHERE table_schema = 'public' AND table_name = 'document_attachments' AND column_name = 'last_integrity_check_at'
      """,
    )
    assert count == 1
