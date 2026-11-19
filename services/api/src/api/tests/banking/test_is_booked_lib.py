"""Port of src/lib/transactions/__tests__/is-booked.test.ts (24): is_transaction_booked, get_primary_journal_entry_id,
get_linked_journal_entry_ids, embedded_voucher_label and assert_transaction_bookable (api.transactions.is_booked,
ported early by banking.api.01).

The pure helpers take the TS's literal rows. For assert_transaction_bookable the TS queued the links read and the
verifikat read; here the transaction_voucher_links rows and the verifikat are database rows (a 'reversed' verifikat
is a posted one moved to reversed with the triggers off), `statements()` stands in for `findCalls`, and a queued
`{ error }` is a read the database refuses (failing_statement).
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.is_booked import (
  assert_transaction_bookable,
  embedded_voucher_label,
  get_linked_journal_entry_ids,
  get_primary_journal_entry_id,
  is_transaction_booked,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestIsTransactionBooked:
  def test_returns_false_for_a_tx_with_no_journal_entry_payments_or_voucher_links(self) -> None:
    tx = {"id": "tx-1", "journal_entry_id": None}
    assert is_transaction_booked(tx) is False
    assert is_transaction_booked(tx, [], []) is False

  def test_returns_true_when_transactions_journal_entry_id_is_set_1_1_case(self) -> None:
    assert is_transaction_booked({"id": "tx-1", "journal_entry_id": "je-1"}) is True

  def test_returns_true_when_a_matching_invoice_payments_row_exists_multi_allocation(self) -> None:
    assert is_transaction_booked({"id": "tx-1", "journal_entry_id": None}, [{"transaction_id": "tx-1"}]) is True

  def test_returns_true_when_a_matching_supplier_invoice_payments_row_exists(self) -> None:
    assert is_transaction_booked({"id": "tx-1", "journal_entry_id": None}, [{"transaction_id": "tx-1"}]) is True

  def test_returns_true_when_a_transaction_voucher_links_row_references_the_tx_bulk_book(self) -> None:
    assert is_transaction_booked({"id": "tx-1", "journal_entry_id": None}, [], [{"transaction_id": "tx-1"}]) is True

  def test_ignores_payment_voucher_link_rows_that_reference_a_different_tx(self) -> None:
    tx = {"id": "tx-1", "journal_entry_id": None}
    assert is_transaction_booked(tx, [{"transaction_id": "tx-other"}], [{"transaction_id": "tx-other"}]) is False


class TestGetPrimaryJournalEntryId:
  def test_returns_null_when_nothing_is_anchored(self) -> None:
    assert get_primary_journal_entry_id({"id": "tx-1", "journal_entry_id": None}) is None

  def test_prefers_transactions_journal_entry_id_when_set(self) -> None:
    tx = {"id": "tx-1", "journal_entry_id": "je-1"}
    payments = [{"transaction_id": "tx-1", "journal_entry_id": "je-payment"}]
    links = [{"transaction_id": "tx-1", "journal_entry_id": "je-link"}]
    assert get_primary_journal_entry_id(tx, payments, links) == "je-1"

  def test_falls_back_to_voucher_link_when_tx_journal_entry_id_is_null(self) -> None:
    tx = {"id": "tx-1", "journal_entry_id": None}
    assert get_primary_journal_entry_id(tx, [], [{"transaction_id": "tx-1", "journal_entry_id": "je-link"}]) == "je-link"

  def test_falls_back_to_invoice_payments_je_when_no_link_exists(self) -> None:
    tx = {"id": "tx-1", "journal_entry_id": None}
    assert get_primary_journal_entry_id(tx, [{"transaction_id": "tx-1", "journal_entry_id": "je-payment"}], []) == "je-payment"

  def test_returns_null_when_matching_payment_has_journal_entry_id_null(self) -> None:
    # Edge: an invoice_payments row that pre-dates the JE creation (the engine's non-blocking JE write can leave this
    # null briefly).
    tx = {"id": "tx-1", "journal_entry_id": None}
    assert get_primary_journal_entry_id(tx, [{"transaction_id": "tx-1", "journal_entry_id": None}], []) is None


class TestGetLinkedJournalEntryIds:
  def test_returns_an_empty_list_for_a_row_with_no_pointer_and_no_junction_rows(self) -> None:
    assert get_linked_journal_entry_ids({"journal_entry_id": None}) == []
    assert get_linked_journal_entry_ids({"journal_entry_id": None, "transaction_voucher_links": []}) == []

  def test_lists_the_pointer_first_then_every_bank_line_junction_verifikat_deduplicated_crm_48_split_row(self) -> None:
    assert get_linked_journal_entry_ids(
      {
        "journal_entry_id": None,
        "transaction_voucher_links": [
          {"journal_entry_id": "je-200", "role": "bank_line"},
          {"journal_entry_id": "je-201", "role": "bank_line"},
          {"journal_entry_id": "je-200", "role": "bank_line"},
        ],
      }
    ) == ["je-200", "je-201"]
    assert get_linked_journal_entry_ids(
      {"journal_entry_id": "je-1", "transaction_voucher_links": [{"journal_entry_id": "je-1", "role": None}, {"journal_entry_id": "je-2"}]}
    ) == ["je-1", "je-2"]

  def test_does_not_count_supplementary_roles_as_a_booking_of_the_bank_line(self) -> None:
    assert (
      get_linked_journal_entry_ids(
        {
          "journal_entry_id": None,
          "transaction_voucher_links": [{"journal_entry_id": "je-res", "role": "other"}, {"journal_entry_id": "je-clr", "role": "clearing"}],
        }
      )
      == []
    )


class TestEmbeddedVoucherLabel:
  def test_formats_series_and_number_and_returns_null_without_an_embedded_voucher(self) -> None:
    assert embedded_voucher_label({"journal_entry_id": "x", "journal_entry": {"voucher_series": "V", "voucher_number": 200}}) == "V200"
    assert embedded_voucher_label({"journal_entry_id": "x", "journal_entry": {"voucher_series": None, "voucher_number": 7}}) == "7"
    assert embedded_voucher_label({"journal_entry_id": "x"}) is None
    assert embedded_voucher_label({"journal_entry_id": "x", "journal_entry": {"voucher_series": "A", "voucher_number": None}}) is None


class World:
  """The TS's queued reads as rows: the bank row's voucher links and the verifikat they name."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.tx_id = str(uuid4())
    self.number = 0

  @property
  def tx(self) -> dict[str, Any]:
    """The TS's TX: an unbooked row."""
    return {"id": self.tx_id, "journal_entry_id": None}

  async def entry(self, status: str = "posted") -> str:
    period = (await self.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": self.company})).scalar()
    period = period or await insert_period(self.session, self.company, self.user.id)
    self.number += 1
    je, _ = await insert_entry(self.session, self.company, self.user.id, period, [("1930", 0, 800), ("6110", 800, 0)], voucher_number=self.number)
    if status != "posted":
      async with replica(self.session):
        await self.session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id"), {"s": status, "id": je})
    return str(je)

  async def link(self, journal_entry_id: str, role: str | None = "bank_line") -> None:
    """A transaction_voucher_links row of the bank row (the transaction itself need not exist: FKs off)."""
    async with replica(self.session):
      await self.session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, CAST(:t AS uuid), CAST(:je AS uuid), -800, coalesce(:role, 'bank_line'))
        """),
        {"u": self.user.id, "c": self.company, "t": self.tx_id, "je": journal_entry_id, "role": role},
      )


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


def _reads(seen: list[str], table: str) -> list[str]:
  return [s for s in seen if f"FROM {table}" in s]


@pytest.mark.asyncio
class TestAssertTransactionBookable:
  async def test_lets_an_unanchored_row_through_after_one_links_read_no_pointer_no_links(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with statements(session) as seen:
      assert await assert_transaction_bookable(session, company, world.tx) == {"ok": True}
    links_reads = _reads(seen, "transaction_voucher_links")
    assert len(links_reads) == 1
    assert "company_id = " in links_reads[0] and "transaction_id = " in links_reads[0]
    assert _reads(seen, "journal_entries") == []

  async def test_refuses_a_row_anchored_only_by_a_bank_line_link_to_a_posted_verifikat_bulk_book_n_1_split(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    je = await world.entry()
    await world.link(je)
    assert await assert_transaction_bookable(session, company, world.tx) == {
      "ok": False,
      "code": "TRANSACTION_ALREADY_CATEGORIZED",
      "journalEntryId": je,
      "via": "link",
    }

  async def test_refuses_a_row_whose_pointer_names_a_posted_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    je = await world.entry()
    assert await assert_transaction_bookable(session, company, {"id": world.tx_id, "journal_entry_id": je}) == {
      "ok": False,
      "code": "TRANSACTION_ALREADY_CATEGORIZED",
      "journalEntryId": je,
      "via": "pointer",
    }

  async def test_reports_bulk_book_n_1_pointer_and_link_name_the_same_verifikat_as_one_pointer_booking(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    je = await world.entry()
    await world.link(je)
    async with statements(session) as seen:
      verdict = await assert_transaction_bookable(session, company, {"id": world.tx_id, "journal_entry_id": je})
    assert verdict == {"ok": False, "code": "TRANSACTION_ALREADY_CATEGORIZED", "journalEntryId": je, "via": "pointer"}
    # One verifikat read, for the one deduplicated id (the TS's `in('id', ['je-1'])`).
    assert len(_reads(seen, "journal_entries")) == 1

  async def test_refuses_a_row_a_correction_re_pointed_onto_the_live_correction_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    # relinkTransactionsToEntry moves the link from the reversed original to the posted correction: the row is booked
    # against the correction.
    correction = await world.entry()
    await world.link(correction)
    verdict = await assert_transaction_bookable(session, company, world.tx)
    assert verdict["ok"] is False and verdict["journalEntryId"] == correction and verdict["via"] == "link"

  async def test_lets_a_row_through_when_its_pointer_and_link_name_a_reversed_verifikat_uncategorize_then_rebook(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    old = await world.entry("reversed")
    await world.link(old)
    assert await assert_transaction_bookable(session, company, {"id": world.tx_id, "journal_entry_id": old}) == {"ok": True}

  async def test_ignores_supplementary_roles_and_never_reads_their_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.link(await world.entry(), "other")
    await world.link(await world.entry(), "clearing")
    async with statements(session) as seen:
      assert await assert_transaction_bookable(session, company, world.tx) == {"ok": True}
    assert _reads(seen, "journal_entries") == []

  async def test_uses_embedded_links_instead_of_re_reading_them(self, session: AsyncSession, company: UUID, world: World) -> None:
    split = await world.entry()
    async with statements(session) as seen:
      verdict = await assert_transaction_bookable(session, company, {**world.tx, "transaction_voucher_links": [{"journal_entry_id": split, "role": None}]})
    assert verdict["ok"] is False and verdict["journalEntryId"] == split and verdict["via"] == "link"
    assert _reads(seen, "transaction_voucher_links") == []

  async def test_fails_closed_when_a_read_fails(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with failing_statement(session, "FROM transaction_voucher_links", "timeout"):
      verdict = await assert_transaction_bookable(session, company, world.tx)
    assert verdict["ok"] is False and verdict["journalEntryId"] is None and verdict["via"] == "read_error"

    await world.link(await world.entry())
    async with failing_statement(session, "FROM journal_entries", "timeout"):
      verdict = await assert_transaction_bookable(session, company, world.tx)
    assert verdict["ok"] is False and verdict["via"] == "read_error"
