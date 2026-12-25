"""Port of src/lib/transactions/__tests__/inbox-underlag.test.ts (38): the functions of
api.transactions.inbox_underlag against the migrated database.

The TS queued each read's answer; here they are rows: transactions, transaction_voucher_links, invoice_inbox_items,
document_attachments and posted verifikat (each JE a real posted entry, so the stamp's FK holds). linkToJournalEntry
was mocked; it is replaced by a recorder that anchors the document as the real one does (`fail_next` makes its next
call raise, the TS's mockRejectedValueOnce). A queued `{ error }` on a read is a statement the database refuses
(failing_statement); the TS's `calls` / `findCalls` assertions read the statements the session sent. readDeliverySiblings
is replaced as the TS mocked it; the pairing rule and the claim run for real.
"""

import json
from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row, insert_document, insert_inbox_item, insert_transaction, replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.transactions import inbox_underlag
from api.transactions.inbox_underlag import (
  complete_inbox_item_on_entry,
  complete_inbox_items_for_booked_transaction,
  propagate_underlag_for_booked_transaction,
  resolve_booked_journal_entry_ids,
  resolve_underlag_anchoring,
  stamp_new_inbox_item_if_document_linked,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def basis(rule_id: str, link_basis: str = "system_derived") -> dict[str, Any]:
  return {"link_basis": link_basis, "link_evidence": {"rule_id": rule_id}}


# A document pinned to the bank row follows the row onto its verifikat.
PIN_BASIS = basis("bank_row_document_pin")


class Link:
  """linkToJournalEntry: records (company_id, document_id, journal_entry_id), and the link basis beside it, and anchors
  the document."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[str, str, str]] = []
    self.bases: list[Mapping[str, Any]] = []
    self.fail_next = False

    async def link(_session: AsyncSession, company_id: Any, document_id: str, journal_entry_id: str, *, link_basis: Mapping[str, Any]) -> dict[str, Any]:
      self.calls.append((str(company_id), str(document_id), str(journal_entry_id)))
      self.bases.append(link_basis)
      if self.fail_next:
        self.fail_next = False
        raise RuntimeError("period locked")
      await session.execute(
        text("UPDATE document_attachments SET journal_entry_id = CAST(:je AS uuid) WHERE id = CAST(:id AS uuid)"), {"je": journal_entry_id, "id": document_id}
      )
      return {}

    monkeypatch.setattr(inbox_underlag, "link_to_journal_entry", link)


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, link: Link) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.link = link

  async def entry(self) -> str:
    return str(await posted_entry(self.session, self.company, self.user))

  async def tx(self, *, journal_entry_id: str | None = None, document_id: str | None = None) -> str:
    async with replica(self.session):
      return str(await insert_transaction(self.session, self.company, self.user.id, journal_entry_id=journal_entry_id, document_id=document_id))

  async def voucher_link(self, tx_id: str, journal_entry_id: str) -> None:
    async with replica(self.session):
      await self.session.execute(
        text(
          """INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount)
             VALUES (:u, :c, CAST(:t AS uuid), CAST(:je AS uuid), 100)"""
        ),
        {"u": self.user.id, "c": self.company, "t": tx_id, "je": journal_entry_id},
      )

  async def doc(self, journal_entry_id: str | None = None) -> str:
    return str(await insert_document(self.session, self.company, self.user.id, journal_entry_id=UUID(journal_entry_id) if journal_entry_id else None))

  async def item(self, tx_id: str | None, document_id: str | None, **columns: Any) -> str:
    return str(
      await insert_inbox_item(
        self.session, self.company, self.user.id, matched_transaction_id=UUID(tx_id) if tx_id else None, document_id=document_id, **columns
      )
    )

  async def item_row(self, item_id: str) -> dict[str, Any]:
    row = await fetch_row(self.session, "invoice_inbox_items", UUID(item_id))
    return {k: str(row[k]) if row[k] else None for k in ("created_journal_entry_id", "matched_transaction_id")}

  async def stamps(self) -> list[str | None]:
    """The created_journal_entry_id of every matched inbox item (the TS's `findCalls('invoice_inbox_items',
    'update')` payloads), in insert order."""
    rows = (
      await self.session.execute(
        text("SELECT created_journal_entry_id FROM invoice_inbox_items WHERE company_id = :c AND created_journal_entry_id IS NOT NULL ORDER BY created_at, id"),
        {"c": self.company},
      )
    ).all()
    return [str(r.created_journal_entry_id) for r in rows]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, company, user, Link(session, monkeypatch))


# ── resolve_booked_journal_entry_ids ──


class TestResolveBookedJournalEntryIds:
  async def test_returns_an_empty_map_without_querying_for_an_empty_id_list(self, world: World) -> None:
    async with statements(world.session) as seen:
      result = await resolve_booked_journal_entry_ids(world.session, world.company, [])
    assert result == {}
    assert seen == []

  async def test_resolves_direct_journal_entry_id_and_falls_back_to_voucher_links(self, world: World) -> None:
    je1, je2 = await world.entry(), await world.entry()
    tx1 = await world.tx(journal_entry_id=je1)
    tx2 = await world.tx()
    await world.voucher_link(tx2, je2)
    result = await resolve_booked_journal_entry_ids(world.session, world.company, [tx1, tx2])
    assert result[tx1] == je1
    assert result[tx2] == je2

  async def test_omits_transactions_booked_by_neither_route(self, world: World) -> None:
    tx1 = await world.tx()
    assert await resolve_booked_journal_entry_ids(world.session, world.company, [tx1]) == {}

  async def test_reads_a_long_id_list_whole(self, world: World) -> None:
    """The TS reads it in slices of 200, so one PostgREST filter never outgrows its URL; here it is one bound array."""
    je1 = await world.entry()
    tx1 = await world.tx(journal_entry_id=je1)
    ids = [*(str(uuid4()) for _ in range(449)), tx1]
    async with statements(world.session) as seen:
      assert await resolve_booked_journal_entry_ids(world.session, world.company, ids) == {tx1: je1}
    assert len([s for s in seen if "FROM transactions" in s]) == 1


# ── propagate_underlag_for_booked_transaction ──


class TestPropagateUnderlagForBookedTransaction:
  async def test_links_the_document_and_stamps_the_matched_item(self, world: World) -> None:
    je1 = await world.entry()
    tx1 = await world.tx()
    doc = await world.doc()
    await world.item(tx1, doc)
    await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert world.link.calls == [(str(world.company), doc, je1)]
    assert world.link.bases == [basis("inbox_item_bank_row_match")]
    assert await world.stamps() == [je1]

  async def test_skips_the_document_write_when_it_already_points_at_the_verifikat(self, world: World) -> None:
    je1 = await world.entry()
    tx1 = await world.tx()
    await world.item(tx1, await world.doc(je1))
    await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert world.link.calls == []
    assert await world.stamps() == [je1]

  async def test_never_steals_a_document_anchored_to_another_verifikat_and_does_not_stamp(self, world: World) -> None:
    je1, other = await world.entry(), await world.entry()
    tx1 = await world.tx()
    await world.item(tx1, await world.doc(other))
    await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert world.link.calls == []
    assert await world.stamps() == []

  async def test_stamps_an_item_without_a_document_no_document_read(self, world: World) -> None:
    je1 = await world.entry()
    tx1 = await world.tx()
    await world.item(tx1, None)
    async with statements(world.session) as seen:
      await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert world.link.calls == []
    assert not any("FROM document_attachments" in s for s in seen)
    assert await world.stamps() == [je1]

  async def test_stamps_every_matched_item_on_a_samlingsverifikat(self, world: World) -> None:
    je1 = await world.entry()
    tx1 = await world.tx()
    await world.item(tx1, None)
    await world.item(tx1, None)
    async with statements(world.session) as seen:
      assert await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1) is None
    assert await world.stamps() == [je1, je1]
    # The shared compare-and-set (accounted#14): each stamp carries the supplier-invoice predicate, so a conversion that
    # claimed an item after the read keeps it.
    writes = [s for s in seen if "UPDATE invoice_inbox_items" in s]
    assert len(writes) == 2
    assert all("created_supplier_invoice_id IS NULL" in s for s in writes)

  async def test_does_not_stamp_when_the_document_link_fails_so_a_re_run_can_still_repair_it(self, world: World) -> None:
    je1 = await world.entry()
    tx1 = await world.tx()
    await world.item(tx1, await world.doc())
    world.link.fail_next = True
    assert await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1) is None
    assert await world.stamps() == []

  # The transaction's own pinned document (transactions.document_id): no inbox item carries it.

  async def test_anchors_the_pinned_document_even_when_no_inbox_item_exists(self, world: World) -> None:
    je1 = await world.entry()
    pin = await world.doc()
    tx1 = await world.tx(document_id=pin)
    await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert world.link.calls == [(str(world.company), pin, je1)]
    assert world.link.bases == [PIN_BASIS]
    assert await world.stamps() == []

  async def test_stamps_the_inbox_item_a_pinned_document_came_from_matched_to_the_transaction_or_not(self, world: World) -> None:
    """Agent feedback seq 1003926: booking anchored the document and left its item "unprocessed" next to it. An item a
    supplier invoice or a verifikat already holds keeps its holder."""
    je1, other = await world.entry(), await world.entry()
    pin = await world.doc()
    tx1 = await world.tx(document_id=pin)
    item = await world.item(None, pin)
    held = await world.item(None, pin, created_journal_entry_id=UUID(other))
    async with replica(world.session):
      invoiced = await world.item(None, pin, created_supplier_invoice_id=uuid4())
    await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert await world.item_row(item) == {"created_journal_entry_id": je1, "matched_transaction_id": None}
    assert (await world.item_row(held))["created_journal_entry_id"] == other
    assert (await world.item_row(invoiced))["created_journal_entry_id"] is None

  async def test_leaves_a_pinned_document_that_already_points_at_this_verifikat_alone_and_stamps_its_inbox_item(self, world: World) -> None:
    je1 = await world.entry()
    pin = await world.doc(je1)
    tx1 = await world.tx(document_id=pin)
    await world.item(None, pin)
    await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert world.link.calls == []
    assert await world.stamps() == [je1]

  async def test_never_steals_a_pinned_document_anchored_to_another_verifikat(self, world: World) -> None:
    je1, other = await world.entry(), await world.entry()
    tx1 = await world.tx(document_id=await world.doc(other))
    await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert world.link.calls == []

  async def test_never_anchors_a_superseded_version_of_a_pinned_document(self, world: World) -> None:
    je1 = await world.entry()
    pin = await world.doc()
    async with replica(world.session):
      await world.session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = CAST(:d AS uuid)"), {"d": pin})
    tx1 = await world.tx(document_id=pin)
    await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert world.link.calls == []

  async def test_still_processes_inbox_items_when_the_pinned_document_link_fails(self, world: World) -> None:
    je1 = await world.entry()
    tx1 = await world.tx(document_id=await world.doc())
    await world.item(tx1, None)
    world.link.fail_next = True
    assert await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1) is None
    assert await world.stamps() == [je1]

  async def test_links_a_document_shared_by_the_pin_and_a_matched_item_only_once(self, world: World) -> None:
    je1 = await world.entry()
    doc = await world.doc()
    tx1 = await world.tx(document_id=doc)
    await world.item(tx1, doc)
    await propagate_underlag_for_booked_transaction(world.session, world.company, tx1, je1)
    assert len(world.link.calls) == 1
    assert await world.stamps() == [je1]


# ── complete_inbox_items_for_booked_transaction ──


class TestCompleteInboxItemsForBookedTransaction:
  async def test_is_a_no_op_for_an_unbooked_transaction(self, world: World) -> None:
    tx1 = await world.tx()
    async with statements(world.session) as seen:
      result = await complete_inbox_items_for_booked_transaction(world.session, world.company, tx1)
    assert result is None
    assert not any("FROM invoice_inbox_items" in s for s in seen)

  async def test_skips_the_resolution_fetch_when_the_caller_passes_the_direct_id(self, world: World) -> None:
    je1 = await world.entry()
    tx1 = await world.tx()
    async with statements(world.session) as seen:
      result = await complete_inbox_items_for_booked_transaction(world.session, world.company, tx1, direct_journal_entry_id=je1)
    assert result == je1
    # The only transactions read is the pin lookup inside the propagation.
    reads = [s for s in seen if "FROM transactions" in s]
    assert len(reads) == 1
    assert "SELECT document_id FROM transactions" in reads[0]

  async def test_resolves_the_samlingsverifikat_through_voucher_links_when_the_direct_id_is_null(self, world: World) -> None:
    je2 = await world.entry()
    tx1 = await world.tx()
    await world.voucher_link(tx1, je2)
    await world.item(tx1, None)
    result = await complete_inbox_items_for_booked_transaction(world.session, world.company, tx1, direct_journal_entry_id=None)
    assert result == je2
    assert await world.stamps() == [je2]

  async def test_anchors_a_pinned_document_against_the_samlingsverifikat_on_attach_after_bulk_book(self, world: World) -> None:
    je2 = await world.entry()
    pin = await world.doc()
    tx1 = await world.tx(document_id=pin)
    await world.voucher_link(tx1, je2)
    result = await complete_inbox_items_for_booked_transaction(world.session, world.company, tx1, direct_journal_entry_id=None)
    assert result == je2
    assert world.link.calls == [(str(world.company), pin, je2)]
    assert world.link.bases == [PIN_BASIS]
    assert await world.stamps() == []


# ── resolve_underlag_anchoring ──


async def _locked_entry(world: World, *, is_closed: bool = False, locked: bool = False) -> str:
  """A posted verifikat in a period of its own (2019+), then closed or locked."""
  from api.tests.ledger.conftest import insert_entry, insert_period

  year = 2010 + int((await world.session.execute(text("SELECT count(*) FROM fiscal_periods WHERE company_id = :c"), {"c": world.company})).scalar_one())
  from datetime import date

  period = await insert_period(world.session, world.company, world.user.id, start=date(year, 1, 1), end=date(year, 12, 31))
  entry, _ = await insert_entry(world.session, world.company, world.user.id, period, [("6200", 100, 0), ("1930", 0, 100)], entry_date=date(year, 6, 1))
  async with replica(world.session):
    await world.session.execute(
      text("UPDATE fiscal_periods SET is_closed = :closed, locked_at = CASE WHEN :locked THEN now() END WHERE id = :p"),
      {"closed": is_closed, "locked": locked, "p": period},
    )
  return str(entry)


class TestResolveUnderlagAnchoring:
  async def test_reads_an_item_without_a_document_as_anchored_without_querying(self, world: World) -> None:
    async with statements(world.session) as seen:
      result = await resolve_underlag_anchoring(world.session, world.company, [{"id": "i1", "document_id": None, "journalEntryId": str(uuid4())}])
    assert result["i1"] == {"status": "anchored", "document_journal_entry_id": None}
    assert seen == []

  async def test_classifies_anchored_unlinked_and_anchored_elsewhere_from_one_batched_select(self, world: World) -> None:
    je1, je2 = await world.entry(), await world.entry()
    doc_a, doc_b, doc_c = await world.doc(je1), await world.doc(), await world.doc(je2)
    async with statements(world.session) as seen:
      result = await resolve_underlag_anchoring(
        world.session,
        world.company,
        [
          {"id": "i-a", "document_id": doc_a, "journalEntryId": je1},
          {"id": "i-b", "document_id": doc_b, "journalEntryId": je1},
          {"id": "i-c", "document_id": doc_c, "journalEntryId": je1},
          {"id": "i-none", "document_id": None, "journalEntryId": je1},
        ],
      )
    assert result["i-a"]["status"] == "anchored"
    assert result["i-b"]["status"] == "unlinked"
    assert result["i-c"] == {"status": "anchored_elsewhere", "document_journal_entry_id": je2}
    assert result["i-none"]["status"] == "anchored"
    assert len([s for s in seen if "FROM document_attachments" in s]) == 1

  async def test_reads_an_unlinked_item_whose_verifikat_sits_in_a_locked_or_closed_period_as_unlinked_locked(self, world: World) -> None:
    je1 = await _locked_entry(world, locked=True)
    je2 = await _locked_entry(world, is_closed=True)
    je_open = await _locked_entry(world)
    doc_a, doc_b, doc_c = await world.doc(), await world.doc(), await world.doc()
    async with replica(world.session):  # anchored before the period was locked
      doc_d = await world.doc(je1)
    async with statements(world.session) as seen:
      result = await resolve_underlag_anchoring(
        world.session,
        world.company,
        [
          {"id": "i-a", "document_id": doc_a, "journalEntryId": je1},
          {"id": "i-b", "document_id": doc_b, "journalEntryId": je2},
          {"id": "i-c", "document_id": doc_c, "journalEntryId": je_open},
          {"id": "i-d", "document_id": doc_d, "journalEntryId": je1},
        ],
      )
    assert result["i-a"] == {"status": "unlinked_locked", "document_journal_entry_id": None}
    assert result["i-b"] == {"status": "unlinked_locked", "document_journal_entry_id": None}
    assert result["i-c"]["status"] == "unlinked"
    # Already anchored: the lock does not matter and it is not looked up.
    assert result["i-d"]["status"] == "anchored"
    # One lock-state read, joined through the entry's own fiscal_period_id (the TS's disambiguated embed).
    lock_reads = [s for s in seen if "FROM journal_entries" in s]
    assert len(lock_reads) == 1
    assert "fp.id = je.fiscal_period_id" in lock_reads[0]

  async def test_keeps_an_unlinked_item_unlinked_retryable_when_the_lock_state_read_fails(self, world: World) -> None:
    je1 = await world.entry()
    doc_a = await world.doc()
    async with failing_statement(world.session, "FROM journal_entries je LEFT JOIN fiscal_periods", "boom"):
      result = await resolve_underlag_anchoring(world.session, world.company, [{"id": "i-a", "document_id": doc_a, "journalEntryId": je1}])
    assert result["i-a"]["status"] == "unlinked"

  async def test_leaves_items_absent_unknown_not_anchored_when_the_document_read_fails(self, world: World) -> None:
    je1 = await world.entry()
    doc_a = await world.doc()
    async with failing_statement(world.session, "FROM document_attachments WHERE id = ANY", "boom"):
      result = await resolve_underlag_anchoring(
        world.session,
        world.company,
        [{"id": "i-a", "document_id": doc_a, "journalEntryId": je1}, {"id": "i-none", "document_id": None, "journalEntryId": je1}],
      )
    assert "i-a" not in result
    assert result["i-none"]["status"] == "anchored"

  async def test_leaves_an_item_absent_when_its_document_row_is_not_returned(self, world: World) -> None:
    result = await resolve_underlag_anchoring(world.session, world.company, [{"id": "i-a", "document_id": str(uuid4()), "journalEntryId": str(uuid4())}])
    assert "i-a" not in result


# ── stamp_new_inbox_item_if_document_linked ──


class TestStampNewInboxItemIfDocumentLinked:
  async def test_stamps_a_just_created_item_whose_document_a_verifikat_took_meanwhile(self, world: World) -> None:
    """Agent feedback seq 1003926: the link committed while extraction ran."""
    je1 = await world.entry()
    doc = await world.doc(je1)
    await world.item(None, doc)
    assert await stamp_new_inbox_item_if_document_linked(world.session, world.company, doc) == je1
    assert await world.stamps() == [je1]

  async def test_leaves_the_item_alone_when_no_verifikat_holds_the_document_or_the_read_fails(self, world: World) -> None:
    doc = await world.doc()
    await world.item(None, doc)
    assert await stamp_new_inbox_item_if_document_linked(world.session, world.company, doc) is None
    linked = await world.doc(await world.entry())
    await world.item(None, linked)
    async with failing_statement(world.session, "FROM document_attachments", "timeout"):
      assert await stamp_new_inbox_item_if_document_linked(world.session, world.company, linked) is None
    assert await world.stamps() == []


# ── complete_inbox_item_on_entry ──


class TestCompleteInboxItemOnEntry:
  """A receipt onto the verifikat its invoice was booked on."""

  BASIS = {"basis": "user_confirmed", "evidence": {"rule_id": "inbox_receipt_pair:invoice_number"}}

  async def complete(self, world: World, item_id: str, document_id: str, journal_entry_id: str) -> str:
    return await complete_inbox_item_on_entry(world.session, world.company, {"id": item_id, "document_id": document_id}, journal_entry_id, self.BASIS)

  async def test_links_the_document_then_stamps_the_item_nothing_else(self, world: World) -> None:
    je1 = await world.entry()
    doc = await world.doc()
    item = await world.item(None, doc)
    async with statements(world.session) as seen:
      assert await self.complete(world, item, doc, je1) == "completed"
    assert world.link.calls == [(str(world.company), doc, je1)]
    assert world.link.bases == [basis("inbox_receipt_pair:invoice_number", "user_confirmed")]
    assert await world.item_row(item) == {"created_journal_entry_id": je1, "matched_transaction_id": None}
    assert not any("UPDATE journal_entries" in s for s in seen)

  async def test_never_moves_a_document_off_another_verifikat_and_then_stamps_nothing(self, world: World) -> None:
    je1, je2 = await world.entry(), await world.entry()
    doc = await world.doc(je2)
    item = await world.item(None, doc)
    assert await self.complete(world, item, doc, je1) == "not_linked"
    assert world.link.calls == []
    assert await world.stamps() == []

  async def test_a_link_the_period_lock_refuses_stamps_nothing(self, world: World) -> None:
    je1 = await world.entry()
    doc = await world.doc()
    item = await world.item(None, doc)
    world.link.fail_next = True
    assert await self.complete(world, item, doc, je1) == "not_linked"
    assert await world.stamps() == []

  async def test_an_item_another_verifikat_already_holds_is_taken(self, world: World) -> None:
    je1, je2 = await world.entry(), await world.entry()
    doc = await world.doc(je1)  # already on this verifikat: no link write
    item = await world.item(None, doc, created_journal_entry_id=UUID(je2))
    assert await self.complete(world, item, doc, je1) == "taken"
    assert world.link.calls == []
    assert await world.stamps() == [je2]


# ── the receipt that came with the invoice follows it onto the row ──


def reading(document_kind: str, **extra: Any) -> dict[str, Any]:
  return {
    "documentKind": document_kind,
    "supplier": {"name": "X Internet Unlimited Company"},
    "invoice": {"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "currency": "SEK"},
    "totals": {"total": 83},
    **extra,
  }


class TestThePairedReceiptFollowsItsInvoiceOntoTheRow:
  @pytest_asyncio.fixture(autouse=True)
  async def _world(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    self.world = world
    self.je1 = await world.entry()
    self.tx1 = await world.tx()
    self.deliveries: list[dict[str, Any]] = []
    # What the delivery read answers beside the invoice it was asked for (an exception raises).
    self.siblings: list[dict[str, Any]] | Exception = []

    async def siblings(_session: Any, _company_id: Any, item: dict[str, Any]) -> dict[str, Any]:
      self.deliveries.append(dict(item))
      if isinstance(self.siblings, Exception):
        raise self.siblings
      return {"items": [item, *self.siblings], "arrival_ids": {}}

    monkeypatch.setattr(inbox_underlag, "read_delivery_siblings", siblings)
    self.invoice_doc, self.receipt_doc = await world.doc(), await world.doc()
    self.invoice = await self.row(self.invoice_doc, reading("supplier_invoice"), self.tx1)
    self.receipt = await self.row(self.receipt_doc, reading("receipt", payment={"method": "card", "cardLast4": "3667"}))
    self.siblings = [await self.pairable(self.receipt)]

  async def row(self, document_id: str, extracted: dict[str, Any], tx_id: str | None = None) -> str:
    item = await self.world.item(tx_id, document_id, source="email", resend_email_id="mail-x")
    await self.world.session.execute(
      text("UPDATE invoice_inbox_items SET extracted_data = CAST(:e AS jsonb) WHERE id = CAST(:i AS uuid)"), {"e": json.dumps(extracted), "i": item}
    )
    return item

  async def pairable(self, item_id: str, **overrides: Any) -> dict[str, Any]:
    return {**await fetch_row(self.world.session, "invoice_inbox_items", UUID(item_id)), "document_journal_entry_id": None, **overrides}

  async def book(self) -> None:
    await propagate_underlag_for_booked_transaction(self.world.session, self.world.company, self.tx1, self.je1)

  async def receipt_is_left(self) -> bool:
    return (await self.world.item_row(self.invoice))["created_journal_entry_id"] == self.je1 and (await self.world.item_row(self.receipt))[
      "created_journal_entry_id"
    ] is None

  async def test_links_the_receipts_document_to_the_same_verifikat_then_stamps_it_and_matches_it_to_the_row(self) -> None:
    await self.book()
    assert self.world.link.calls[1:] == [(str(self.world.company), self.receipt_doc, self.je1)]
    assert self.world.link.bases[1:] == [basis("inbox_receipt_pair:invoice_number")]
    assert await self.world.item_row(self.invoice) == {"created_journal_entry_id": self.je1, "matched_transaction_id": self.tx1}
    assert await self.world.item_row(self.receipt) == {"created_journal_entry_id": self.je1, "matched_transaction_id": self.tx1}
    # The delivery is read from the invoice as it stood before its stamp.
    [asked] = self.deliveries
    assert (asked["id"], asked["created_journal_entry_id"]) == (self.invoice, None)

  async def test_leaves_a_receipt_matched_to_another_bank_row_alone_another_payment(self) -> None:
    self.siblings = [await self.pairable(self.receipt, matched_transaction_id=uuid4())]
    await self.book()
    assert await self.receipt_is_left()

  async def test_takes_nothing_along_for_an_invoice_that_came_alone(self) -> None:
    self.siblings = []
    await self.book()
    assert await self.receipt_is_left()
    assert len(self.world.link.calls) == 1

  async def test_takes_nothing_along_for_a_receipt_that_is_not_the_same_purchase(self) -> None:
    self.siblings = [await self.pairable(self.receipt, extracted_data=reading("receipt", totals={"total": 90}))]
    await self.book()
    assert await self.receipt_is_left()
    assert len(self.world.link.calls) == 1

  async def test_a_receipt_whose_document_is_on_another_verifikat_stays_in_the_inbox_and_the_booking_stands(self) -> None:
    elsewhere = await self.world.entry()
    await self.world.session.execute(
      text("UPDATE document_attachments SET journal_entry_id = CAST(:je AS uuid) WHERE id = CAST(:d AS uuid)"), {"je": elsewhere, "d": self.receipt_doc}
    )
    await self.book()
    assert await self.receipt_is_left()

  async def test_never_fails_the_booking_when_the_delivery_cannot_be_read(self) -> None:
    self.siblings = RuntimeError("boom")
    await self.book()
    assert await self.receipt_is_left()


async def test_the_links_basis_is_stored_on_the_document(session: AsyncSession, company: UUID, user: User) -> None:
  """The real link_to_journal_entry, which the cases above replace, writes the columns the anchoring hands it."""
  je1 = await posted_entry(session, company, user)
  doc = await insert_document(session, company, user.id)
  async with replica(session):
    tx1 = await insert_transaction(session, company, user.id, document_id=doc)
  await propagate_underlag_for_booked_transaction(session, company, str(tx1), str(je1))
  row = await fetch_row(session, "document_attachments", doc)
  assert (row["journal_entry_id"], row["link_basis"], row["link_evidence"]) == (je1, PIN_BASIS["link_basis"], PIN_BASIS["link_evidence"])
