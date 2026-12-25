"""Port of src/lib/receipt-hunt/__tests__/document-claims.test.ts (12) and
document-claims-many-documents.test.ts (1) over
api.expenses.receipt_hunt.document_claims. The TS queued the two Supabase reads; here they are rows: waiting link
proposals in pending_operations and a transaction the document is attached to."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.expenses.receipt_hunt.document_claims import (
  DocumentClaim,
  conflicting_voucher_claims,
  load_document_claims,
  load_document_claims_and_waiting_links,
  shared_document_warning,
)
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

  # crm#1207: a copy row archives a new file at approval; the document itself stays free, so it is no claim another link
  # could collide with.
  async def test_skips_the_copy_rows_of_a_waiting_batch(self, session: AsyncSession, company: UUID, user: User) -> None:
    doc, op, je27, je2 = str(await insert_document(session, company, user.id)), uuid4(), str(uuid4()), str(uuid4())
    links = [{"document_id": doc, "journal_entry_id": je27, "copy": True}, {"document_id": doc, "journal_entry_id": je2}]
    await insert_operation(session, company, user, op, "link_documents_to_vouchers", {"links": links})
    claims = await load_document_claims(session, company, [doc])
    assert claims[doc] == [{"document_id": doc, "operation_id": str(op), "transaction_id": None, "journal_entry_id": je2}]

  # crm#1171 item 9: a single link staged as a copy leaves the document free too.
  async def test_skips_a_waiting_single_link_staged_as_a_copy(self, session: AsyncSession, company: UUID, user: User) -> None:
    doc = str(await insert_document(session, company, user.id))
    await insert_operation(session, company, user, uuid4(), "link_document_to_voucher", {"document_id": doc, "journal_entry_id": str(uuid4()), "copy": True})
    assert doc not in await load_document_claims(session, company, [doc])

  async def test_counts_the_single_voucher_links_waiting_from_the_same_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    doc = str(await insert_document(session, company, user.id))
    for operation_type, params in (
      ("link_document_to_voucher", {"document_id": str(uuid4()), "journal_entry_id": str(uuid4())}),
      ("link_document_to_voucher", {"document_id": str(uuid4()), "journal_entry_id": str(uuid4())}),
      ("link_documents_to_vouchers", {"links": []}),
      ("attach_document_to_transaction", {"document_id": str(uuid4()), "transaction_id": str(uuid4())}),
    ):
      await insert_operation(session, company, user, uuid4(), operation_type, params)
    claims, waiting_voucher_links = await load_document_claims_and_waiting_links(session, company, [doc])
    assert waiting_voucher_links == 2
    assert claims == {}

  # The TS split the read into requests a gateway takes; the port reads all 250 in one bound statement.
  async def test_finds_the_bank_row_of_each_of_250_documents(self, session: AsyncSession, company: UUID, user: User) -> None:
    bank_row = {}
    for _ in range(250):
      document = await insert_document(session, company, user.id)
      bank_row[str(document)] = str(await insert_transaction(session, company, user.id, document_id=document))
    claims = await load_document_claims(session, company, list(bank_row))
    assert claims == {doc: [{"document_id": doc, "operation_id": None, "transaction_id": tx, "journal_entry_id": None}] for doc, tx in bank_row.items()}

  async def test_asks_nothing_when_there_are_no_documents(self, session: AsyncSession, company: UUID) -> None:
    assert len(await load_document_claims(session, company, [])) == 0


PENDING_FIRST = {"document_id": "doc-1", "operation_id": "9d329d0d-061f", "transaction_id": "331ace55-cc90", "journal_entry_id": None}


class TestSharedDocumentWarning:
  # crm#1950: a document sits on one bank row at a time, so two attaches of it never both hold: the later approval moves it.
  def test_warns_when_the_same_invoice_is_proposed_for_the_twin_charge_the_later_approval_gets_it(self) -> None:
    note = shared_document_warning([PENDING_FIRST], {"transaction_id": "9158cf8d-11de"})
    assert note is not None
    assert "förslag 9d329d0d" in note
    assert "banktransaktion 331ace55" in note
    assert "en banktransaktion i taget" in note
    assert "godkänns sist" in note
    assert "Godkänn båda" not in note
    # An invoice paid in parts: a copy on the second verifikat, never two rows sharing one document.
    assert "betalats i flera delar" in note
    assert "exakt kopia" in note

  def test_says_the_document_moves_here_when_another_bank_transaction_already_holds_it(self) -> None:
    attached = {"document_id": "doc-1", "operation_id": None, "transaction_id": "abcdef12-3456", "journal_entry_id": None}
    note = shared_document_warning([attached], {"transaction_id": "9158cf8d-11de"})
    assert note is not None
    assert "banktransaktion abcdef12" in note
    assert "flyttas underlaget hit och den andra transaktionen blir utan" in note
    assert "godkänns sist" not in note
    assert "Godkänn båda" not in note

  # crm#1158: once a verifikat is on either side, only one verifikat can ever hold the document.
  def test_never_invites_approving_both_when_a_verifikat_is_involved_and_says_a_statement_needs_a_copy_per_verifikat(self) -> None:
    pending_voucher = {"document_id": "doc-1", "operation_id": "7a1b2c3d-0000", "transaction_id": None, "journal_entry_id": "e1e2e3e4-0000"}
    from_bank = shared_document_warning([pending_voucher], {"transaction_id": "9158cf8d-11de"})
    for note in (from_bank, shared_document_warning([PENDING_FIRST], {"journal_entry_id": "je-1"})):
      assert note is not None
      assert "Ett underlag kan bara kopplas till en verifikation" in note
      assert "egen kopia per verifikation" in note
      assert "koppla en exakt kopia" in note
      for absent in ("ladda upp", "flera delar", "Godkänn båda"):
        assert absent not in note
    assert from_bank is not None
    assert "förslag 7a1b2c3d (verifikat e1e2e3e4)" in from_bank

  def test_does_not_warn_about_the_link_being_staged_itself(self) -> None:
    assert shared_document_warning([PENDING_FIRST], {"transaction_id": "331ace55-cc90"}) is None
    assert shared_document_warning([], {"transaction_id": "tx-1"}) is None

  def test_names_a_transaction_the_document_is_already_attached_to(self) -> None:
    note = shared_document_warning(
      [{"document_id": "doc-1", "operation_id": None, "transaction_id": "abcdef12-3456", "journal_entry_id": None}], {"journal_entry_id": "je-1"}
    )
    assert note is not None
    assert "banktransaktion abcdef12" in note


def _claim(**over: str) -> DocumentClaim:
  claim: DocumentClaim = {"document_id": "doc-1", "operation_id": None, "transaction_id": None, "journal_entry_id": None}
  return {**claim, **over}  # type: ignore[typeddict-item]


class TestConflictingVoucherClaims:
  def test_returns_a_waiting_link_to_a_different_verifikat(self) -> None:
    # Only one of the two could ever commit (crm#1158).
    other = _claim(operation_id="op-a", journal_entry_id="je-other")
    assert conflicting_voucher_claims([other], "je-target") == [other]

  def test_ignores_the_same_verifikat_a_waiting_bank_link_and_a_transaction_the_document_is_pinned_to(self) -> None:
    claims = [
      _claim(operation_id="op-a", journal_entry_id="je-target"),
      _claim(operation_id="op-b", transaction_id="tx-1"),
      _claim(transaction_id="tx-2"),
    ]
    assert conflicting_voucher_claims(claims, "je-target") == []
