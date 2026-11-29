"""Port of src/lib/receipt-hunt/__tests__/document-claims.test.ts (purchasing.api.04) over
api.expenses.receipt_hunt.document_claims. The TS queued the two Supabase reads; here they are rows: waiting link
proposals in pending_operations and a transaction the document is attached to."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.expenses.receipt_hunt.document_claims import load_document_claims, shared_document_warning
from api.models.user import User
from api.tests.banking.conftest import insert_document, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def insert_operation(
  session: AsyncSession, company: UUID, user: User, op_id: UUID, operation_type: str, params: dict[str, Any], status: str = "pending"
) -> None:
  await session.execute(
    text("""
      INSERT INTO pending_operations (id, user_id, company_id, operation_type, status, title, params, preview_data)
      VALUES (:id, :u, :c, :type, :status, 'Koppla underlag', CAST(:params AS jsonb), '{}')
    """),
    {"id": op_id, "u": user.id, "c": company, "type": operation_type, "status": status, "params": json.dumps(params)},
  )


@pytest.mark.asyncio
class TestLoadDocumentClaims:
  async def test_collects_waiting_links_single_and_batch_and_transactions_the_document_is_attached_to(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    doc1, doc2, other = [str(await insert_document(session, company, user.id)) for _ in range(3)]
    op_a, op_b = sorted([uuid4(), uuid4()], key=str)
    tx1, je9, je8 = str(uuid4()), str(uuid4()), str(uuid4())
    await insert_operation(session, company, user, op_a, "attach_document_to_transaction", {"document_id": doc1, "transaction_id": tx1})
    await insert_operation(
      session,
      company,
      user,
      op_b,
      "link_documents_to_vouchers",
      {"links": [{"document_id": doc2, "journal_entry_id": je9}, {"document_id": other, "journal_entry_id": je8}]},
    )
    # A settled link no longer waits; another operation type is not a link.
    await insert_operation(session, company, user, uuid4(), "link_document_to_voucher", {"document_id": doc1}, status="committed")
    await insert_operation(session, company, user, uuid4(), "create_customer", {"document_id": doc1})
    tx7 = await insert_transaction(session, company, user.id, document_id=UUID(doc1))

    claims = await load_document_claims(session, company, [doc1, doc2])
    assert claims[doc1] == [
      {"document_id": doc1, "operation_id": str(op_a), "transaction_id": tx1, "journal_entry_id": None},
      {"document_id": doc1, "operation_id": None, "transaction_id": str(tx7), "journal_entry_id": None},
    ]
    assert claims[doc2] == [{"document_id": doc2, "operation_id": str(op_b), "transaction_id": None, "journal_entry_id": je9}]
    assert other not in claims

  async def test_asks_nothing_when_there_are_no_documents(self, session: AsyncSession, company: UUID) -> None:
    assert len(await load_document_claims(session, company, [])) == 0


PENDING_FIRST = {"document_id": "doc-1", "operation_id": "9d329d0d-061f", "transaction_id": "331ace55-cc90", "journal_entry_id": None}


class TestSharedDocumentWarning:
  def test_warns_when_the_same_invoice_is_proposed_for_the_twin_charge(self) -> None:
    note = shared_document_warning([PENDING_FIRST], {"transaction_id": "9158cf8d-11de"})
    assert note is not None
    assert "förslag 9d329d0d" in note
    assert "banktransaktion 331ace55" in note
    assert "betalats i flera delar" in note

  def test_does_not_warn_about_the_link_being_staged_itself(self) -> None:
    assert shared_document_warning([PENDING_FIRST], {"transaction_id": "331ace55-cc90"}) is None
    assert shared_document_warning([], {"transaction_id": "tx-1"}) is None

  def test_names_a_transaction_the_document_is_already_attached_to(self) -> None:
    note = shared_document_warning(
      [{"document_id": "doc-1", "operation_id": None, "transaction_id": "abcdef12-3456", "journal_entry_id": None}], {"journal_entry_id": "je-1"}
    )
    assert note is not None
    assert "banktransaktion abcdef12" in note
