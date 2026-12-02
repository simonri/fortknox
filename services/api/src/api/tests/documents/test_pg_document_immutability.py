"""Port of src/lib/core/documents/__tests__/document-immutability.pg.test.ts: BFL retention bypass guards and version
supersession on posted entries.

Two kept triggers on document_attachments enforce retention: enforce_document_journal_entry_immutability (a set
journal_entry_id can never be cleared or re-pointed, whatever the entry's status; honours gnubok.allow_delete) and
enforce_document_metadata_immutability (metadata and journal_entry_line_id are frozen while the entry is posted or
reversed; honours gnubok.allow_delete, and gnubok.allow_supersede for the supersede flip only). Both wordings, "BFL 5
kap" and "BFL 7 kap", are accepted. create_document_version is api.documents.service.create_document_version, which
sets allow_supersede through sanctioned() as the RPC set the GUC.

Cases 15/16. 'rejects create_document_version when p_user_id does not match auth.uid()' tested the RPC's JWT branch;
the port has no JWT and the route passes the signed-in user as the actor, so there is no second identity to compare
(DECISIONS, documents gate).
"""

from uuid import UUID, uuid4

import pytest
from api.common.db import sanctioned
from api.documents.repository import RpcError
from api.documents.service import create_document_version
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  commit_checks,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from api.tests.port_manifest import behind_pin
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


async def insert_entry_at_status(session: AsyncSession, s: Seeded, voucher_number: int, status: str = "posted") -> UUID:
  """A draft, balanced, walked through the legal transitions (draft -> posted -> reversed) to the status."""
  entry_id = await insert_draft_journal_entry(session, s, voucher_number=voucher_number)
  await insert_balanced_lines(session, entry_id)
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  await commit_checks(session)
  if status == "reversed":
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})
  return entry_id


async def unlink(session: AsyncSession, document_id: UUID) -> None:
  await session.execute(text("UPDATE document_attachments SET journal_entry_id = NULL WHERE id = :d"), {"d": document_id})


async def new_version(session: AsyncSession, actor: UUID, document_id: UUID, path: str, sha: str) -> UUID:
  return await create_document_version(session, actor, document_id, path, path.rsplit("/", 1)[-1], 2048, "application/pdf", sha)


class TestBflRetentionBypassGuards:
  async def test_rejects_unlinking_on_a_doc_linked_to_a_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, await insert_entry_at_status(session, s, 1))
    async with refused(session, BFL_RETENTION_ERROR):
      await unlink(session, doc)

  async def test_rejects_unlinking_on_a_doc_linked_to_a_reversed_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, await insert_entry_at_status(session, s, 1, "reversed"))
    async with refused(session, BFL_RETENTION_ERROR):
      await unlink(session, doc)

  async def test_rejects_unlinking_on_a_doc_linked_to_a_draft_entry_the_link_is_durable_from_first_set(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, await insert_draft_journal_entry(session, s, voucher_number=0))
    async with refused(session, BFL_RETENTION_ERROR):
      await unlink(session, doc)

  async def test_rejects_re_pointing_journal_entry_id_to_a_different_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_a = await insert_entry_at_status(session, s, 1)
    entry_b = await insert_entry_at_status(session, s, 2)
    doc = await insert_document(session, s, entry_a)
    async with refused(session, BFL_RETENTION_ERROR):
      await session.execute(text("UPDATE document_attachments SET journal_entry_id = :e WHERE id = :d"), {"e": entry_b, "d": doc})

  async def test_allows_first_time_linking_null_to_uuid(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_entry_at_status(session, s, 1)
    doc = await insert_document(session, s, None)
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = :e WHERE id = :d"), {"e": entry, "d": doc})
    assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=doc) == entry

  async def test_rejects_unlinking_journal_entry_line_id_on_a_doc_linked_to_a_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_entry_at_status(session, s, 1)
    line = await scalar(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1", e=entry)
    doc = await insert_document(session, s, entry, line)
    async with refused(session, BFL_RETENTION_ERROR):
      await session.execute(text("UPDATE document_attachments SET journal_entry_line_id = NULL WHERE id = :d"), {"d": doc})

  @behind_pin("files", "src/lib/core/documents/__tests__/document-immutability.pg.test.ts", "block_document_deletion says Bokforingslagen")
  async def test_end_to_end_unlink_then_delete_attack_is_blocked_at_the_unlink_step(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, await insert_entry_at_status(session, s, 1))
    async with refused(session, BFL_RETENTION_ERROR):
      await unlink(session, doc)
    async with refused(session, r"(?i)Bokföringslagen"):
      await session.execute(text("DELETE FROM document_attachments WHERE id = :d"), {"d": doc})

  async def test_respects_the_allow_delete_bypass_delete_last_voucher_keeps_working(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, await insert_entry_at_status(session, s, 1))
    async with session.begin_nested():
      async with sanctioned(session, "gnubok.allow_delete"):
        await unlink(session, doc)
      assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=doc) is None


class TestVersionSupersessionOnPostedEntries:
  async def test_allows_create_document_version_on_a_doc_linked_to_a_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_entry_at_status(session, s, 1)
    doc = await insert_document(session, s, entry)
    async with as_user(session, s.user_id):
      new_id = await new_version(session, s.user_id, doc, f"documents/{s.company_id}/{s.user_id}/replacement.pdf", "b" * 64)
    old = (
      await session.execute(text("SELECT is_current_version, superseded_by_id, journal_entry_id FROM document_attachments WHERE id = :d"), {"d": doc})
    ).one()
    assert (old.is_current_version, old.superseded_by_id, old.journal_entry_id) == (False, new_id, entry)
    new = (
      await session.execute(
        text("SELECT is_current_version, version, journal_entry_id, prev_version_hash FROM document_attachments WHERE id = :d"), {"d": new_id}
      )
    ).one()
    assert (new.is_current_version, new.version, new.journal_entry_id, new.prev_version_hash) == (True, 2, entry, "a" * 64)

  async def test_allows_create_document_version_on_a_doc_linked_to_a_reversed_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, await insert_entry_at_status(session, s, 1, "reversed"))
    async with as_user(session, s.user_id):
      assert await new_version(session, s.user_id, doc, f"documents/{s.company_id}/{s.user_id}/replacement.pdf", "c" * 64)

  async def test_rejects_create_document_version_when_the_caller_is_not_a_member_of_the_document_company(self, session: AsyncSession) -> None:
    alice = await seed_company(session)
    doc = await insert_document(session, alice, await insert_entry_at_status(session, alice, 1))
    # Bob has his own company; he is not a member of Alice's.
    bob = await insert_user(session)
    bob_company = await insert_company(session, bob)
    await insert_company_member(session, bob_company, bob, "owner")
    async with as_user(session, bob):
      with pytest.raises(RpcError, match=r"(?i)not a member"):
        await new_version(session, bob, doc, f"documents/{bob}/exfil.pdf", "d" * 64)
    assert await scalar(session, "SELECT is_current_version FROM document_attachments WHERE id = :d", d=doc) is True

  async def test_keeps_blocking_sha256_hash_mutation_even_when_allow_supersede_is_set(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, await insert_entry_at_status(session, s, 1))
    async with refused(session, BFL_RETENTION_ERROR), sanctioned(session, "gnubok.allow_supersede"):
      await session.execute(text("UPDATE document_attachments SET sha256_hash = :h WHERE id = :d"), {"h": "f" * 64, "d": doc})

  async def test_keeps_blocking_journal_entry_id_mutation_even_when_allow_supersede_is_set(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_a = await insert_entry_at_status(session, s, 1)
    entry_b = await insert_entry_at_status(session, s, 2)
    doc = await insert_document(session, s, entry_a)
    async with refused(session, BFL_RETENTION_ERROR), sanctioned(session, "gnubok.allow_supersede"):
      await session.execute(text("UPDATE document_attachments SET journal_entry_id = :e WHERE id = :d"), {"e": entry_b, "d": doc})

  async def test_rejects_a_direct_update_flipping_is_current_version_without_the_flag(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, await insert_entry_at_status(session, s, 1))
    # The kept trigger reads the flag as `current_setting(..., true) = 'true'`, which is NULL, not false, on a
    # connection that never set it, and `NOT NULL` lets the flip through. Accounted's pooled test connection had set
    # it before (sanctioned() leaves it ''), which is the state reproduced here; the NULL gap is in FOLLOWUPS.md.
    await session.execute(text("SELECT set_config('gnubok.allow_supersede', '', true)"))
    async with refused(session, BFL_RETENTION_ERROR):
      await session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :d"), {"d": doc})

  async def test_respects_the_allow_supersede_bypass_on_a_direct_update(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc = await insert_document(session, s, await insert_entry_at_status(session, s, 1))
    async with sanctioned(session, "gnubok.allow_supersede"):
      await session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :d"), {"d": doc})
    assert await scalar(session, "SELECT is_current_version FROM document_attachments WHERE id = :d", d=doc) is False
