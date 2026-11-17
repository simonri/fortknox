"""Port of tests/pg/detach-underlag-duplicate.pg.test.ts (support case 2026-08-24), against
api.documents.repository.detach_underlag_duplicate, the port of the RPC.

The one sanctioned path for removing a redundant duplicate underlag from a posted verifikat: only a byte-identical
duplicate (sha256 equal to a remaining anchored sibling) leaves; pinned, last, non-duplicate, unposted and
locked-period documents are refused; the audit row is readable (company_id set); the direct UPDATE stays blocked by
enforce_document_journal_entry_immutability.

The RPC refused a non-member caller from its JWT branch (42501 "not a member"). The port has no JWT: the route passes
the signed-in member of its active company, so a non-member cannot name another company, and the repository's role
check refuses one that reaches it, with the RPC's writer-role message (DECISIONS documents.api.01).
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.documents.repository import RpcError, detach_underlag_duplicate
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, insert_transaction, insert_user, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def make_hash() -> str:
  return uuid4().hex.ljust(64, "0")


async def attach_document(
  session: AsyncSession, s: Seeded, journal_entry_id: UUID | None, *, file_name: str = "underlag.pdf", sha256: str | None = None
) -> UUID:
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
      "sha": sha256 or make_hash(),
    },
  )
  return document_id


async def insert_entry(session: AsyncSession, s: Seeded, voucher_number: int) -> UUID:
  return await insert_posted_journal_entry(
    session,
    s,
    voucher_number=voucher_number,
    entry_date=date(2026, 6, 10),
    description=f"detach test {voucher_number}",
    lines=(Line("1930", debit_amount=100), Line("3001", credit_amount=100)),
  )


async def seed_duplicate_pair(session: AsyncSession, s: Seeded, voucher_number: int) -> tuple[UUID, UUID, UUID]:
  """Entry + an anchored duplicate pair (same sha256): (entry, kept, dup)."""
  entry_id = await insert_entry(session, s, voucher_number)
  sha = make_hash()
  kept = await attach_document(session, s, entry_id, file_name="kept.pdf", sha256=sha)
  dup = await attach_document(session, s, entry_id, file_name="dup.pdf", sha256=sha)
  return entry_id, kept, dup


async def detach(session: AsyncSession, s: Seeded, document_id: UUID, user_id: UUID | None = None) -> dict:
  return await detach_underlag_duplicate(session, s.company_id, str(document_id), user_id or s.user_id)


class TestDetachUnderlagDuplicate:
  async def test_detaches_a_duplicate_and_writes_a_reader_visible_audit_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id, kept, dup = await seed_duplicate_pair(session, s, 1)

    async with as_user(session, s.user_id, s.company_id):
      result = await detach(session, s, dup)
      assert result["detached"] is True
      assert result["remaining_documents"] == 1
      assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=dup) is None
      assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=kept) == entry_id

      # The explicit provenance row, not the generic write_audit_log trigger row: company_id set (what the member's
      # read filters on), the actor recorded, the detach description.
      audit = (
        await session.execute(
          text("""
            SELECT company_id, actor_id FROM audit_log
            WHERE table_name = 'document_attachments' AND record_id = :id AND action = 'UPDATE' AND description LIKE 'Dubblett-underlag%'
          """),
          {"id": dup},
        )
      ).all()
      assert len(audit) == 1
      assert (audit[0].company_id, audit[0].actor_id) == (s.company_id, s.user_id)

  async def test_refuses_to_detach_the_last_anchored_underlag(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_entry(session, s, 1)
    only = await attach_document(session, s, entry_id)
    async with as_user(session, s.user_id, s.company_id):
      with pytest.raises(RpcError, match="sista underlaget"):
        await detach(session, s, only)

  async def test_refuses_to_detach_a_non_duplicate_even_with_siblings_present(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_entry(session, s, 1)
    await attach_document(session, s, entry_id, file_name="faktura.pdf")
    receipt = await attach_document(session, s, entry_id, file_name="betalkvitto.pdf")
    async with as_user(session, s.user_id, s.company_id):
      with pytest.raises(RpcError, match="inte en dubblett"):
        await detach(session, s, receipt)

  async def test_refuses_to_detach_from_a_reversed_storno_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id, _, dup = await seed_duplicate_pair(session, s, 1)
    # posted -> reversed is the transition the immutability trigger permits.
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})
    async with as_user(session, s.user_id, s.company_id):
      with pytest.raises(RpcError, match="bokförda verifikat"):
        await detach(session, s, dup)

  async def test_refuses_to_detach_a_document_pinned_to_a_bank_transaction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_entry(session, s, 1)
    sha = make_hash()
    await attach_document(session, s, entry_id, file_name="other.pdf", sha256=sha)
    pinned = await attach_document(session, s, entry_id, file_name="pinned.pdf", sha256=sha)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-100, description="pinned tx")
    # NULL -> doc pin is the allowed direction on the transactions side.
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": pinned, "t": tx})
    async with as_user(session, s.user_id, s.company_id):
      with pytest.raises(RpcError, match="banktransaktion"):
        await detach(session, s, pinned)

  async def test_refuses_a_caller_who_is_not_a_member_of_the_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    _, _, dup = await seed_duplicate_pair(session, s, 1)
    outsider = await insert_user(session)
    async with as_user(session, outsider):
      with pytest.raises(RpcError, match="skrivbehörighet"):
        await detach(session, s, dup, outsider)
    assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=dup) is not None

  async def test_refuses_when_the_fiscal_period_is_closed(self, session: AsyncSession) -> None:
    # Seeded open (the period-lock triggers block inserting posted entries and anchored docs into a closed period),
    # then closed.
    s = await seed_company(session)
    _, _, dup = await seed_duplicate_pair(session, s, 1)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
    async with as_user(session, s.user_id, s.company_id):
      with pytest.raises(RpcError, match="stängd eller låst"):
        await detach(session, s, dup)

  async def test_keeps_the_direct_update_path_blocked_by_the_immutability_trigger(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    _, _, dup = await seed_duplicate_pair(session, s, 1)
    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, "BFL_DOCUMENT_IMMUTABILITY"):
        await session.execute(text("UPDATE document_attachments SET journal_entry_id = NULL WHERE id = :id"), {"id": dup})
