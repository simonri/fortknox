"""Port of tests/pg/transactions-document-id.pg.test.ts (5): transactions.document_id references
document_attachments(id) ON DELETE RESTRICT, and the kept SQL trigger enforce_transactions_document_immutability
refuses detaching or swapping a document that has already reached a journal entry (BFL 5 kap 6 §). The TS wrote
through the superuser pool; here the rows go through the test's session on the trusted path.
"""

from uuid import UUID, uuid4

import pytest
from api.tests.banking.pg_world import scalar
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_document(session: AsyncSession, s: Seeded) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""INSERT INTO document_attachments
              (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
            VALUES (:id, :u, :c, 'test.pdf', 'application/pdf', 1024, :path, :sha, 'file_upload')"""),
    {"id": document_id, "u": s.user_id, "c": s.company_id, "path": f"documents/{s.company_id}/test.pdf", "sha": uuid4().hex.ljust(64, "0")},
  )
  return document_id


async def insert_transaction(session: AsyncSession, s: Seeded, document_id: UUID | None = None) -> UUID:
  transaction_id = uuid4()
  await session.execute(
    text("""INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, document_id)
            VALUES (:id, :u, :c, '2026-05-01', 'Test tx', -1000, 'SEK', :doc)"""),
    {"id": transaction_id, "u": s.user_id, "c": s.company_id, "doc": document_id},
  )
  return transaction_id


async def document_of(session: AsyncSession, transaction_id: UUID) -> UUID | None:
  return await scalar(session, "SELECT document_id FROM transactions WHERE id = :id", id=transaction_id)


class TestTransactionsDocumentId:
  async def test_attaches_a_document_to_a_transaction_and_reads_it_back(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc_id = await insert_document(session, s)
    tx_id = await insert_transaction(session, s, doc_id)
    assert await document_of(session, tx_id) == doc_id

  async def test_on_delete_restrict_blocks_deletion_of_a_doc_still_pinned_to_a_tx(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc_id = await insert_document(session, s)
    await insert_transaction(session, s, doc_id)

    async with refused(session, "violates foreign key constraint|still referenced"):
      await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": doc_id})

  async def test_detaching_first_then_deleting_the_doc_succeeds(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc_id = await insert_document(session, s)
    tx_id = await insert_transaction(session, s, doc_id)

    await session.execute(text("UPDATE transactions SET document_id = NULL WHERE id = :id"), {"id": tx_id})
    await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": doc_id})

    assert await scalar(session, "SELECT COUNT(*)::text FROM document_attachments WHERE id = :id", id=doc_id) == "0"

  async def test_blocks_update_that_detaches_a_document_already_linked_to_a_journal_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc_id = await insert_document(session, s)
    tx_id = await insert_transaction(session, s, doc_id)
    je_id = await insert_draft_journal_entry(session, s, voucher_number=1, description="Test")

    # The categorize propagation: the document is now räkenskapsinformation.
    await session.execute(text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :id"), {"je": je_id, "id": doc_id})

    async with refused(session, "BFL_DOCUMENT_IMMUTABILITY"):
      await session.execute(text("UPDATE transactions SET document_id = NULL WHERE id = :id"), {"id": tx_id})

    # And swapping to a different document is refused too.
    other_doc_id = await insert_document(session, s)
    async with refused(session, "BFL_DOCUMENT_IMMUTABILITY"):
      await session.execute(text("UPDATE transactions SET document_id = :doc WHERE id = :id"), {"doc": other_doc_id, "id": tx_id})

  async def test_allows_detach_when_the_document_is_not_yet_on_a_journal_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    doc_id = await insert_document(session, s)
    tx_id = await insert_transaction(session, s, doc_id)

    await session.execute(text("UPDATE transactions SET document_id = NULL WHERE id = :id"), {"id": tx_id})

    assert await document_of(session, tx_id) is None
