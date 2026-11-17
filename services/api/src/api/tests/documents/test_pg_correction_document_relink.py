"""Port of src/lib/core/bookkeeping/__tests__/correction-document-relink.pg.test.ts, against
api.documents.service.relink_documents_to_correction, the port of the RPC (20260704103000).

The RPC is the only legal path for moving underlag from a corrected (reversed) entry to its correction: the
immutability triggers block the direct UPDATE unconditionally, the port validates the correction chain and moves the
documents under gnubok.allow_correction_relink. The cases reproduce the production failure ([storno]
relinkDocumentsToEntry: BFL_DOCUMENT_IMMUTABILITY), show the relink works, and that every abuse path stays blocked.

Cases 8/9. 'rejects a spoofed p_user_id from an authenticated session' tested the RPC's JWT branch (auth.uid() must
equal p_user_id). The port has no JWT: the caller (bookkeeping's storno service) passes the acting user, so there is
no second identity to compare (DECISIONS, documents gate). 'accepts a service-role caller with an explicit
p_user_id' becomes: an explicit user_id outside any user context is accepted.
"""

from uuid import UUID, uuid4

import pytest
from api.common.db import sanctioned
from api.documents.repository import RpcError
from api.documents.service import relink_documents_to_correction
from api.tests.fixtures.pg import Seeded, as_user, commit_checks, insert_balanced_lines, insert_draft_journal_entry, insert_user, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BFL_RETENTION_ERROR = r"(?i)BFL [57] kap"


async def insert_document(session: AsyncSession, s: Seeded, journal_entry_id: UUID | None, journal_entry_line_id: UUID | None = None) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, journal_entry_id, journal_entry_line_id)
      VALUES (:id, :u, :c, :path, 'underlag.pdf', 1024, 'application/pdf', :sha, :je, :jel)
    """),
    {
      "id": document_id,
      "u": s.user_id,
      "c": s.company_id,
      "path": f"documents/{s.user_id}/{document_id}.pdf",
      "sha": "a" * 64,
      "je": journal_entry_id,
      "jel": journal_entry_line_id,
    },
  )
  return document_id


async def insert_entry_at_status(session: AsyncSession, s: Seeded, voucher_number: int, status: str = "posted", correction_of_id: UUID | None = None) -> UUID:
  entry_id = await insert_draft_journal_entry(session, s, voucher_number=voucher_number)
  await insert_balanced_lines(session, entry_id)
  if correction_of_id is not None:
    # Drafts are mutable: set the correction link before posting; the immutability trigger blocks changing it after.
    await session.execute(text("UPDATE journal_entries SET correction_of_id = :o WHERE id = :id"), {"o": correction_of_id, "id": entry_id})
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  await commit_checks(session)
  if status == "reversed":
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})
  return entry_id


async def seed_correction_pair(session: AsyncSession, s: Seeded) -> tuple[UUID, UUID]:
  """A reversed original and its posted correction, mirroring correctEntry()'s end state."""
  original = await insert_entry_at_status(session, s, 1, "reversed")
  correction = await insert_entry_at_status(session, s, 2, correction_of_id=original)
  return original, correction


class TestRelinkDocumentsToCorrection:
  async def test_reproduces_the_production_failure_direct_relink_update_is_blocked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original, correction = await seed_correction_pair(session, s)
    doc = await insert_document(session, s, original)
    async with refused(session, BFL_RETENTION_ERROR):
      await session.execute(
        text("UPDATE document_attachments SET journal_entry_id = :c, journal_entry_line_id = NULL WHERE id = :d"), {"c": correction, "d": doc}
      )

  async def test_moves_underlag_along_a_genuine_correction_chain_and_clears_the_line_link(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original, correction = await seed_correction_pair(session, s)
    line = await scalar(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1", e=original)
    doc = await insert_document(session, s, original, line)
    async with as_user(session, s.user_id):
      assert await relink_documents_to_correction(session, s.user_id, original, correction) == 1
    after = (await session.execute(text("SELECT journal_entry_id, journal_entry_line_id FROM document_attachments WHERE id = :d"), {"d": doc})).one()
    assert (after.journal_entry_id, after.journal_entry_line_id) == (correction, None)
    # The move is auditable.
    audits = await scalar(
      session,
      "SELECT count(*) FROM audit_log WHERE table_name = 'document_attachments' AND record_id = :r AND description LIKE 'Relinked%'",
      r=original,
    )
    assert audits == 1

  async def test_accepts_an_explicit_user_id_outside_any_user_context(self, session: AsyncSession) -> None:
    """Accounted: 'accepts a service-role caller with an explicit p_user_id (pending-operations executor)'."""
    s = await seed_company(session)
    original, correction = await seed_correction_pair(session, s)
    await insert_document(session, s, original)
    assert await relink_documents_to_correction(session, s.user_id, original, correction) == 1

  async def test_rejects_when_the_target_is_not_the_correction_of_the_source(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await insert_entry_at_status(session, s, 1, "reversed")
    # Posted, but with no correction_of_id link back to the original.
    unrelated = await insert_entry_at_status(session, s, 2)
    await insert_document(session, s, original)
    with pytest.raises(RpcError, match=r"(?i)not the correction of"):
      await relink_documents_to_correction(session, s.user_id, original, unrelated)

  async def test_rejects_when_the_source_entry_is_not_reversed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await insert_entry_at_status(session, s, 1)  # still posted
    correction = await insert_entry_at_status(session, s, 2, correction_of_id=original)
    with pytest.raises(RpcError, match=r"(?i)not reversed"):
      await relink_documents_to_correction(session, s.user_id, original, correction)

  async def test_rejects_a_caller_who_is_not_a_member_of_the_entries_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original, correction = await seed_correction_pair(session, s)
    bob = await insert_user(session)
    async with as_user(session, bob):
      with pytest.raises(RpcError, match=r"(?i)not a member"):
        await relink_documents_to_correction(session, bob, original, correction)

  async def test_guc_stays_narrow_journal_entry_id_to_null_is_blocked_even_with_the_relink_flag(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original, _ = await seed_correction_pair(session, s)
    doc = await insert_document(session, s, original)
    # Clearing to NULL would be a soft-delete bypass of BFL 7 kap 2 §: it must raise even under the flag.
    async with refused(session, BFL_RETENTION_ERROR), sanctioned(session, "gnubok.allow_correction_relink"):
      await session.execute(text("UPDATE document_attachments SET journal_entry_id = NULL WHERE id = :d"), {"d": doc})

  async def test_guc_stays_narrow_sha256_hash_mutation_is_blocked_even_with_the_relink_flag(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original, _ = await seed_correction_pair(session, s)
    doc = await insert_document(session, s, original)
    async with refused(session, BFL_RETENTION_ERROR), sanctioned(session, "gnubok.allow_correction_relink"):
      await session.execute(text("UPDATE document_attachments SET sha256_hash = :h WHERE id = :d"), {"h": "f" * 64, "d": doc})
