"""Port of src/lib/documents/__tests__/deletion.test.ts (11 cases). readDocumentDeletePins reads real rows (the TS
answered a queued double); its failure case refuses one read in the database."""

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from api.common.structured_errors import get_error_entry
from api.documents.deletion import (
  DocumentDeletePins,
  can_delete_document,
  document_delete_refusal,
  inbox_items_left_empty,
  offers_document_delete,
  read_document_delete_pins,
)
from api.tests.documents.conftest import insert_doc, seed
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FREE = DocumentDeletePins()
UNLINKED: dict[str, Any] = {"journal_entry_id": None, "journal_entry_line_id": None}
BOOKED = {"created_journal_entry_id": "je-1", "created_supplier_invoice_id": None}
CONVERTED = {"created_journal_entry_id": None, "created_supplier_invoice_id": "si-1"}
NEVER_BOOKED = {"created_journal_entry_id": None, "created_supplier_invoice_id": None}


def pins(**over: Any) -> DocumentDeletePins:
  return DocumentDeletePins(**over)


class TestCanDeleteDocument:
  async def test_allows_a_document_tied_to_no_verifikat(self) -> None:
    assert can_delete_document({"journal_entry_id": None, "journal_entry_line_id": None}) is True
    assert can_delete_document({}) is True

  async def test_refuses_a_document_linked_to_a_verifikat(self) -> None:
    assert can_delete_document({"journal_entry_id": "je-1", "journal_entry_line_id": None}) is False

  async def test_refuses_a_document_linked_to_a_verifikat_line_even_without_the_entry_link(self) -> None:
    assert can_delete_document({"journal_entry_id": None, "journal_entry_line_id": "line-1"}) is False


class TestDocumentDeleteRefusal:
  async def test_lets_a_document_nothing_holds_go(self) -> None:
    assert document_delete_refusal(UNLINKED, FREE) is None

  async def test_lets_the_files_of_an_inbox_item_that_was_never_booked_or_converted_go(self) -> None:
    assert document_delete_refusal(UNLINKED, pins(inbox_items=[NEVER_BOOKED])) is None

  @pytest.mark.parametrize(
    ("doc", "held", "block", "code"),
    [
      ({"journal_entry_id": "je-1"}, FREE, "verifikat", "DOC_DELETE_LINKED"),
      ({"journal_entry_line_id": "line-1"}, FREE, "verifikat", "DOC_DELETE_LINKED"),
      (UNLINKED, DocumentDeletePins(supplier_invoice=True), "supplier_invoice", "DOC_DELETE_SUPPLIER_INVOICE_UNDERLAG"),
      (UNLINKED, DocumentDeletePins(expense_claim=True), "expense_claim", "DOC_DELETE_EXPENSE_CLAIM_UNDERLAG"),
      (UNLINKED, DocumentDeletePins(inbox_items=[NEVER_BOOKED, BOOKED]), "booked_inbox_item", "DOC_DELETE_BOOKED_INBOX_ITEM"),
      (UNLINKED, DocumentDeletePins(inbox_items=[CONVERTED]), "booked_inbox_item", "DOC_DELETE_BOOKED_INBOX_ITEM"),
      (UNLINKED, DocumentDeletePins(bank_transaction=True), "bank_transaction", "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION"),
    ],
    ids=["verifikat", "verifikat line", "supplier invoice", "utlägg", "booked inbox item", "converted inbox item", "bank transaction"],
  )
  async def test_refuses_with_its_own_code_and_the_swedish_text_of_that_code(
    self, doc: dict[str, Any], held: DocumentDeletePins, block: str, code: str
  ) -> None:
    refusal = document_delete_refusal(doc, held)
    assert refusal is not None and (refusal.block, refusal.code) == (block, code)
    entry = get_error_entry(code)
    assert entry is not None
    assert refusal.message == entry.message_sv
    assert entry.http_status == 409

  async def test_refuses_a_signing_request_with_its_own_code_and_the_swedish_text_of_that_code(self) -> None:
    refusal = document_delete_refusal(UNLINKED, pins(signing_request=True))
    assert refusal is not None and (refusal.block, refusal.code) == ("signing_request", "SIGNING_DOCUMENT_IN_USE")
    entry = get_error_entry("SIGNING_DOCUMENT_IN_USE")
    assert entry is not None
    assert refusal.message == entry.message_sv
    assert entry.http_status == 409

  async def test_answers_a_verifikat_link_first_whatever_else_holds_the_document(self) -> None:
    held = DocumentDeletePins(supplier_invoice=True, expense_claim=True, bank_transaction=True, inbox_items=[BOOKED])
    refusal = document_delete_refusal({"journal_entry_id": "je-1"}, held)
    assert refusal is not None and refusal.block == "verifikat"


class TestOffersDocumentDelete:
  async def test_matches_document_delete_refusal_over_all_240_combinations(self) -> None:
    docs: list[dict[str, Any]] = [UNLINKED, {"journal_entry_id": "je-1"}, {"journal_entry_line_id": "line-1"}]
    inbox_sets = [[], [NEVER_BOOKED], [BOOKED], [CONVERTED], [NEVER_BOOKED, CONVERTED]]
    combos = [
      (doc, DocumentDeletePins(supplier_invoice=si, expense_claim=ec, bank_transaction=bt, inbox_items=items, signing_request=sr))
      for doc in docs
      for si in (False, True)
      for ec in (False, True)
      for bt in (False, True)
      for items in inbox_sets
      for sr in (False, True)
    ]
    assert len(combos) == 240
    for doc, held in combos:
      assert offers_document_delete(doc, held) is (document_delete_refusal(doc, held) is None)
    assert len([1 for doc, held in combos if offers_document_delete(doc, held)]) == 2


class TestReadDocumentDeletePins:
  async def test_reads_every_pin_scoped_to_the_company_including_the_received_peppol_xml(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    params = {"c": seeded.company_id, "u": seeded.user_id, "d": doc}
    supplier = (await session.execute(text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Lev') RETURNING id"), params)).scalar_one()
    await session.execute(
      text("""
        INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, document_id)
        VALUES (:c, :u, :s, 1, 'F-1', :day, :day, :d)
      """),
      {**params, "s": supplier, "day": date(2026, 6, 1)},
    )
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": tx})
    file_item = (
      await session.execute(
        text("INSERT INTO invoice_inbox_items (company_id, user_id, document_id, status, source) VALUES (:c, :u, :d, 'received', 'upload') RETURNING id"),
        params,
      )
    ).scalar_one()
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    xml_item = (
      await session.execute(
        text("""
          INSERT INTO invoice_inbox_items (company_id, user_id, created_journal_entry_id, status, source, channel_context)
          VALUES (:c, :u, :e, 'received', 'peppol', jsonb_build_object('peppol_xml_document_id', CAST(:d AS text)))
          RETURNING id
        """),
        {**params, "e": entry, "d": str(doc)},
      )
    ).scalar_one()
    # Another company's pin on the same document id never counts.
    other = await seed(session, name="Annat AB")
    await session.execute(
      text("INSERT INTO invoice_inbox_items (company_id, user_id, status, source, document_id) VALUES (:c, :u, 'received', 'upload', :d)"),
      {"c": other.company_id, "u": other.user_id, "d": doc},
    )
    found = await read_document_delete_pins(session, seeded.company_id, doc)
    assert (found.supplier_invoice, found.expense_claim, found.bank_transaction) == (True, False, True)
    # Each item with what inbox_items_left_empty weighs: its id, its files and its bank match.
    unmatched = {"matched_transaction_id": None}
    assert found.inbox_items == [
      {"id": file_item, "document_id": doc, "peppol_xml_document_id": None, **unmatched, **NEVER_BOOKED},
      {
        "id": xml_item,
        "document_id": None,
        "peppol_xml_document_id": str(doc),
        **unmatched,
        "created_journal_entry_id": entry,
        "created_supplier_invoice_id": None,
      },
    ]

  async def test_pins_a_document_an_open_signing_request_covers_without_reading_its_signers(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    await _signing_request(session, seeded, doc, "open")
    assert (await read_document_delete_pins(session, seeded.company_id, doc)).signing_request is True

  async def test_pins_a_closed_request_someone_signed_and_lets_one_nobody_signed_go(self, session: AsyncSession, seeded: Seeded) -> None:
    signed_doc, unsigned_doc = await insert_doc(session, seeded), await insert_doc(session, seeded)
    signed = await _signing_request(session, seeded, signed_doc, "completed", column="signed_document_id")
    # The same request's evidence package is held by the same signature.
    evidence_doc = await insert_doc(session, seeded)
    await session.execute(text("UPDATE signing_requests SET evidence_document_id = :d WHERE id = :r"), {"d": evidence_doc, "r": signed})
    # The signature record_signing_signature would have made: seeded with the signer guards off (a signer is created
    # pending and only that RPC signs it), not a path the code under test takes.
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(
      text("""
        INSERT INTO signing_request_signers
          (company_id, signing_request_id, position, name, token_hash, status, signed_at, bankid_given_name, bankid_surname, user_visible_data)
        VALUES (:c, :r, 1, 'Anna', :t, 'signed', now(), 'Anna', 'Andersson', 'text')
      """),
      {"c": seeded.company_id, "r": signed, "t": "d" * 64},
    )
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    assert (await read_document_delete_pins(session, seeded.company_id, signed_doc)).signing_request is True
    assert (await read_document_delete_pins(session, seeded.company_id, evidence_doc)).signing_request is True
    await _signing_request(session, seeded, unsigned_doc, "cancelled")
    assert (await read_document_delete_pins(session, seeded.company_id, unsigned_doc)).signing_request is False

  async def test_treats_no_rows_as_no_pin(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await read_document_delete_pins(session, seeded.company_id, uuid4()) == FREE

  async def test_throws_with_the_sqlstate_when_a_pin_cannot_be_read(self, session: AsyncSession, seeded: Seeded) -> None:
    await session.execute(text("REVOKE ALL ON expense_claims FROM PUBLIC"))
    await session.execute(text("CREATE ROLE test_no_expense_claims"))
    await session.execute(text("GRANT SELECT ON supplier_invoices, transactions, invoice_inbox_items TO test_no_expense_claims"))
    await session.execute(text("SET LOCAL ROLE test_no_expense_claims"))
    with pytest.raises(Exception) as raised:
      await read_document_delete_pins(session, seeded.company_id, uuid4())
    assert getattr(raised.value, "code", None) == "42501"


async def _signing_request(session: AsyncSession, seeded: Seeded, doc: Any, status: str, column: str = "document_id") -> Any:
  """A signing request covering `doc` through `column` (its own document, or the signed or evidence copy)."""
  own = doc if column == "document_id" else await insert_doc(session, seeded)
  covers = "" if column == "document_id" else f", {column}"
  covered = "" if column == "document_id" else ", :d"
  # A closed request carries the time it closed (signing_requests_check1..3); only a completed one has copies (check4).
  closed_at = {"completed": "completed_at", "declined": "declined_at", "cancelled": "cancelled_at"}.get(status)
  stamp = f", {closed_at}" if closed_at else ""
  stamped = ", now()" if closed_at else ""
  sql = (
    f"INSERT INTO signing_requests (company_id, created_by, created_via, document_id, document_sha256, title, expires_at, status{covers}{stamp}) "
    + f"VALUES (:c, :u, 'app', :own, :h, 'Avtal', now() + interval '30 days', :status{covered}{stamped}) RETURNING id"
  )
  params = {"c": seeded.company_id, "u": seeded.user_id, "own": own, "h": "c" * 64, "status": status, "d": doc}
  return (await session.execute(text(sql), params)).scalar_one()


# crm#1565: deleting a document nulls its inbox item's document_id (ON DELETE SET NULL); an item left with nothing goes
# with the document instead of staying in Behöver dig with a reading and no underlag.
def _item(**over: Any) -> dict[str, Any]:
  return {"id": "item-1", "document_id": "doc-1", "peppol_xml_document_id": None, "matched_transaction_id": None, **NEVER_BOOKED, **over}


def _left_empty(document_id: str, items: list[dict[str, Any]]) -> list[str]:
  return inbox_items_left_empty(document_id, items)


class TestInboxItemsLeftEmpty:
  async def test_takes_an_unbooked_item_whose_only_file_is_the_document(self) -> None:
    assert _left_empty("doc-1", [_item()]) == ["item-1"]

  async def test_takes_an_e_invoice_whose_file_and_received_xml_are_both_the_document_once(self) -> None:
    xml_only = _item(peppol_xml_document_id="doc-1")
    assert _left_empty("doc-1", [xml_only, xml_only]) == ["item-1"]

  @pytest.mark.parametrize(
    "over",
    [
      {"peppol_xml_document_id": "doc-xml"},
      {"document_id": "doc-pdf", "peppol_xml_document_id": "doc-1"},
      {"matched_transaction_id": "tx-1"},
      BOOKED,
      CONVERTED,
    ],
    ids=[
      "an e-invoice that keeps its received XML",
      "an e-invoice that keeps its PDF when the XML goes",
      "an item matched to a bank transaction",
      "a booked item",
      "an item turned into a supplier invoice",
    ],
  )
  async def test_keeps(self, over: dict[str, Any]) -> None:
    assert _left_empty("doc-1", [_item(**over)]) == []

  async def test_never_takes_an_item_read_without_its_id_or_files_the_refusal_only_shape(self) -> None:
    assert _left_empty("doc-1", [NEVER_BOOKED]) == []
    assert _left_empty("doc-1", [{**NEVER_BOOKED, "id": "item-1"}]) == []
