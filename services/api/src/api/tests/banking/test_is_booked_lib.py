"""Port of src/lib/transactions/__tests__/is-booked.test.ts (56): get_primary_journal_entry_id,
get_linked_journal_entry_ids, embedded_voucher_label, assert_transaction_bookable, decide_bank_row_rebooking (and its
by-id door), bank_row_refusal_code and read_named_bank_rows (api.transactions.is_booked).

The pure helpers take the TS's literal rows. For the gates the TS queued each read's answer; here the
transaction_voucher_links rows and the verifikat are database rows (a 'reversed' verifikat is a posted one moved to
reversed with the triggers off, a standing correction a posted one with correction_of_id), `statements()` stands in for
`findCalls`, and a queued `{ error }` is a read the database refuses (failing_statement).
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.is_booked import (
  assert_transaction_bookable,
  bank_row_refusal_code,
  decide_bank_row_rebooking,
  decide_bank_row_rebooking_by_id,
  embedded_voucher_label,
  get_linked_journal_entry_ids,
  get_primary_journal_entry_id,
  read_named_bank_rows,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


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
    assert embedded_voucher_label({"journal_entry_id": "x", "journal_entry": {"voucher_series": None, "voucher_number": 7}}) == "A7"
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

  def pointing_at(self, journal_entry_id: str, **columns: Any) -> dict[str, Any]:
    return {"id": self.tx_id, "journal_entry_id": journal_entry_id, **columns}

  async def entry(self, status: str = "posted", *, number: int | None = None, **columns: Any) -> str:
    period = (await self.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": self.company})).scalar()
    period = period or await insert_period(self.session, self.company, self.user.id)
    self.number += 1
    je, _ = await insert_entry(self.session, self.company, self.user.id, period, [("1930", 0, 800), ("6110", 800, 0)], voucher_number=number or self.number)
    if status != "posted" or columns:
      values = {"status": status, **columns}
      async with replica(self.session):
        await self.session.execute(text(f"UPDATE journal_entries SET {', '.join(f'{k} = :{k}' for k in values)} WHERE id = :id"), {**values, "id": je})
    return str(je)

  async def booked_from(self, status: str = "posted", *, number: int | None = None, tx_id: str | None = None) -> str:
    """A verifikat booked from the bank row, as the categorize and book doors write it."""
    return await self.entry(status, number=number, source_type="bank_transaction", source_id=UUID(tx_id or self.tx_id))

  async def correction_of(self, original: str, *, number: int | None = None) -> str:
    """The posted correction standing in for a reversed verifikat."""
    return await self.entry(number=number, source_type="correction", correction_of_id=UUID(original))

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


BOOKED_FROM = "source_type = 'bank_transaction'"
STANDING_CORRECTION = "public.standing_correction("
CORRECTION_ROW = "FROM journal_entries WHERE company_id = $1 AND id = CAST("
READ_ERROR = {"outcome": "refuse", "via": "read_error", "journalEntryId": None, "voucher": None, "replaceable": False, "undo": None}


def _booked_from_reads(seen: list[str]) -> list[str]:
  return [s for s in _reads(seen, "journal_entries") if BOOKED_FROM in s]


def _anchor_reads(seen: list[str]) -> list[str]:
  return [s for s in _reads(seen, "journal_entries") if "id = ANY(" in s and BOOKED_FROM not in s]


def booked(journal_entry_id: str | None, via: str, **extra: Any) -> dict[str, Any]:
  return {"ok": False, "code": "TRANSACTION_ALREADY_CATEGORIZED", "journalEntryId": journal_entry_id, "via": via, **extra}


def refused(via: str, journal_entry_id: str | None, voucher: str | None, undo: str | None, replaceable: bool = False) -> dict[str, Any]:
  return {"outcome": "refuse", "via": via, "journalEntryId": journal_entry_id, "voucher": voucher, "replaceable": replaceable, "undo": undo}


@pytest.mark.asyncio
class TestAssertTransactionBookable:
  async def test_lets_an_unanchored_row_through_after_the_links_read_and_the_booked_from_read(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with statements(session) as seen:
      assert await assert_transaction_bookable(session, company, world.tx) == {"ok": True}
    links_reads = _reads(seen, "transaction_voucher_links")
    assert len(links_reads) == 1
    assert "company_id = " in links_reads[0] and "transaction_id = " in links_reads[0]
    # Nothing anchors it, so the posted verifikat booked from it are asked, on their own index
    # (journal_entries_posted_bank_source_idx).
    [named] = _reads(seen, "journal_entries")
    assert "company_id = " in named and BOOKED_FROM in named and "source_id = ANY(" in named and "status IN ('posted', 'reversed')" in named

  # #203: the claim after the posting never landed, so the verifikat stood beside a row its pointer and links read as open,
  # and the row was booked a second time.
  async def test_refuses_a_row_no_anchor_names_that_a_posted_verifikat_was_booked_from_naming_it(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    await world.booked_from(number=40)
    first = await world.booked_from(number=31)
    # The lowest voucher number first: the verifikat that booked the row first.
    assert await assert_transaction_bookable(session, company, world.tx) == booked(first, "named", voucher="A31")

  async def test_matches_the_row_however_the_door_spelled_its_id(self, session: AsyncSession, company: UUID, world: World) -> None:
    world.tx_id = "aa11bb22-0000-4000-8000-000000000001"
    first = await world.booked_from(number=31)
    verdict = await assert_transaction_bookable(session, company, {"id": world.tx_id.upper(), "journal_entry_id": None})
    assert verdict == booked(first, "named", voucher="A31")

  async def test_asks_nothing_more_about_a_row_its_pointer_or_a_link_already_books(self, session: AsyncSession, company: UUID, world: World) -> None:
    je = await world.entry()
    async with statements(session) as seen:
      await assert_transaction_bookable(session, company, world.pointing_at(je))
    assert len(_anchor_reads(seen)) == len(_reads(seen, "journal_entries")) == 1

  async def test_lets_a_row_through_after_a_storno_of_what_booked_it_only_posted_verifikat_booked_from_the_row_count(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    old = await world.booked_from("reversed")
    async with statements(session) as seen:
      assert await assert_transaction_bookable(session, company, world.pointing_at(old)) == {"ok": True}
    assert len(_anchor_reads(seen)) == len(_booked_from_reads(seen)) == 1

  async def test_opens_a_row_whose_booked_from_verifikat_was_reversed_by_a_storno_nothing_books_its_money_on(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    await world.booked_from("reversed")
    # Not booked from the row: a storno is 'storno', and no correction.
    await world.entry(source_type="storno", source_id=UUID(world.tx_id))
    async with statements(session) as seen:
      assert await assert_transaction_bookable(session, company, world.tx) == {"ok": True}
    assert len([s for s in seen if STANDING_CORRECTION in s]) == 1

  async def test_refuses_a_row_whose_booked_from_verifikat_was_corrected_naming_the_correction_that_books_its_money(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    correction = await world.correction_of(await world.booked_from("reversed", number=31), number=40)
    assert await assert_transaction_bookable(session, company, world.tx) == booked(correction, "named", voucher="A40")

  async def test_asks_no_second_time_about_a_stale_pointer_read_posted_anchors_already_asked_about(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    old = await world.booked_from("reversed")
    async with statements(session) as seen:
      assert await assert_transaction_bookable(session, company, world.pointing_at(old)) == {"ok": True}
    assert len([s for s in seen if STANDING_CORRECTION in s]) == 1

  async def test_fails_closed_when_the_booked_from_read_fails(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with failing_statement(session, BOOKED_FROM, "timeout"):
      assert await assert_transaction_bookable(session, company, world.tx) == booked(None, "read_error")

  async def test_refuses_a_row_anchored_only_by_a_bank_line_link_to_a_posted_verifikat_bulk_book_n_1_split(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    je = await world.entry()
    await world.link(je)
    assert await assert_transaction_bookable(session, company, world.tx) == booked(je, "link")

  async def test_refuses_a_row_whose_pointer_names_a_posted_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    je = await world.entry()
    assert await assert_transaction_bookable(session, company, world.pointing_at(je)) == booked(je, "pointer")

  async def test_reports_bulk_book_n_1_pointer_and_link_name_the_same_verifikat_as_one_pointer_booking(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    je = await world.entry()
    await world.link(je)
    async with statements(session) as seen:
      verdict = await assert_transaction_bookable(session, company, world.pointing_at(je))
    assert verdict == booked(je, "pointer")
    # One verifikat read, for the one deduplicated id (the TS's `in('id', ['je-1'])`).
    assert len(_reads(seen, "journal_entries")) == 1

  async def test_refuses_a_row_a_correction_re_pointed_onto_the_live_correction_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    # relinkTransactionsToEntry moves the link from the reversed original to the posted correction: the row is booked
    # against the correction.
    correction = await world.correction_of(await world.entry("reversed"))
    await world.link(correction)
    assert await assert_transaction_bookable(session, company, world.tx) == booked(correction, "link")

  async def test_lets_a_row_through_when_its_pointer_and_link_name_a_reversed_verifikat_uncategorize_then_rebook(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    old = await world.entry("reversed")
    await world.link(old)
    async with statements(session) as seen:
      assert await assert_transaction_bookable(session, company, world.pointing_at(old)) == {"ok": True}
    assert len([s for s in seen if STANDING_CORRECTION in s]) == 1

  async def test_refuses_a_row_whose_pointer_names_a_verifikat_a_standing_correction_replaced_as_a_link(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    old = await world.entry("reversed")
    correction = await world.correction_of(old, number=13)
    assert await assert_transaction_bookable(session, company, world.pointing_at(old)) == booked(correction, "link")

  async def test_asks_for_no_correction_while_every_anchor_names_a_posted_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    pointer, linked = await world.entry(), await world.entry()
    await world.link(linked)
    async with statements(session) as seen:
      await assert_transaction_bookable(session, company, world.pointing_at(pointer))
    assert [s for s in seen if STANDING_CORRECTION in s] == []

  async def test_a_link_at_a_reversed_verifikat_counts_while_a_correction_of_it_stands_as_a_pointer_does(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    old = await world.entry("reversed")
    await world.link(old)
    correction = await world.correction_of(old, number=7)
    assert await assert_transaction_bookable(session, company, world.tx) == booked(correction, "link")

  async def test_a_link_at_a_reversed_verifikat_with_no_correction_books_nothing(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.link(await world.entry("reversed"))
    assert await assert_transaction_bookable(session, company, world.tx) == {"ok": True}

  async def test_ignores_supplementary_roles_and_never_reads_their_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.link(await world.entry(), "other")
    await world.link(await world.entry(), "clearing")
    async with statements(session) as seen:
      assert await assert_transaction_bookable(session, company, world.tx) == {"ok": True}
    assert _anchor_reads(seen) == []
    assert len(_booked_from_reads(seen)) == 1

  async def test_uses_embedded_links_instead_of_re_reading_them(self, session: AsyncSession, company: UUID, world: World) -> None:
    split = await world.entry()
    async with statements(session) as seen:
      verdict = await assert_transaction_bookable(session, company, {**world.tx, "transaction_voucher_links": [{"journal_entry_id": split, "role": None}]})
    assert verdict == booked(split, "link")
    assert _reads(seen, "transaction_voucher_links") == []

  async def test_fails_closed_when_a_read_fails(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with failing_statement(session, "FROM transaction_voucher_links", "timeout"):
      assert await assert_transaction_bookable(session, company, world.tx) == booked(None, "read_error")

    linked = {**world.tx, "transaction_voucher_links": [{"journal_entry_id": await world.entry(), "role": "bank_line"}]}
    async with failing_statement(session, "id = ANY(", "timeout"):
      assert await assert_transaction_bookable(session, company, linked) == booked(None, "read_error")

    stale = await world.entry("reversed")
    async with failing_statement(session, STANDING_CORRECTION, "timeout"):
      assert await assert_transaction_bookable(session, company, world.pointing_at(stale)) == booked(None, "read_error")

    await world.correction_of(stale)
    async with failing_statement(session, CORRECTION_ROW, "timeout"):
      assert await assert_transaction_bookable(session, company, world.pointing_at(stale)) == booked(None, "read_error")


@pytest.mark.asyncio
class TestDecideBankRowRebooking:
  async def test_lets_an_unbooked_row_through(self, session: AsyncSession, company: UUID, world: World) -> None:
    assert await decide_bank_row_rebooking(session, company, world.tx, replace=False) == {"outcome": "open"}

  async def test_refuses_the_rows_own_categorization_unless_asked_and_says_it_may_be_reversed(self, session: AsyncSession, company: UUID, world: World) -> None:
    own = await world.booked_from(number=12)
    assert await decide_bank_row_rebooking(session, company, world.pointing_at(own), replace=False) == refused("pointer", own, "A12", "uncategorize", True)

  async def test_replaces_the_rows_own_categorization_when_asked(self, session: AsyncSession, company: UUID, world: World) -> None:
    own = await world.booked_from()
    assert await decide_bank_row_rebooking(session, company, world.pointing_at(own), replace=True) == {"outcome": "replace", "journalEntryId": own}

  async def test_replaces_a_bulk_book_n_1_booking_pointer_and_link_name_the_same_own_verifikat_as_one_booking(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    own = await world.booked_from()
    await world.link(own)
    assert await decide_bank_row_rebooking(session, company, world.pointing_at(own), replace=True) == {"outcome": "replace", "journalEntryId": own}

  async def test_never_replaces_a_reconciliation_link_even_when_asked(self, session: AsyncSession, company: UUID, world: World) -> None:
    sie = await world.entry(number=7, source_type="import")
    row = world.pointing_at(sie, reconciliation_method="manual")
    assert await decide_bank_row_rebooking(session, company, row, replace=True) == refused("reconciliation", sie, "A7", "unlink")

  async def test_never_replaces_a_link_only_row_a_samlingsverifikat_with_n_1_even_when_asked(self, session: AsyncSession, company: UUID, world: World) -> None:
    samling = await world.entry(number=40)
    await world.link(samling)
    assert await decide_bank_row_rebooking(session, company, world.tx, replace=True) == refused("link", samling, "A40", "reverse_voucher")

  async def test_never_replaces_a_pointer_booked_from_another_source_a_customer_payment_an_utlagg_payout(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    paid = await world.entry(number=12, source_type="supplier_invoice_paid", source_id=uuid4())
    assert await decide_bank_row_rebooking(session, company, world.pointing_at(paid), replace=True) == refused("pointer", paid, "A12", "uncategorize")

  async def test_never_replaces_the_rows_own_verifikat_while_a_link_names_another_posted_one_a_1_n_split(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    own = await world.booked_from(number=12)
    await world.link(own)
    await world.link(await world.entry(number=13))
    assert await decide_bank_row_rebooking(session, company, world.pointing_at(own), replace=True) == refused("pointer", own, "A12", "uncategorize")

  async def test_refuses_an_ignored_row_before_it_reads_anything_the_row_can_carry_no_verifikat(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    async with statements(session) as seen:
      verdict = await decide_bank_row_rebooking(session, company, {**world.tx, "is_ignored": True}, replace=True)
    assert verdict == refused("ignored", None, None, "restore")
    assert seen == []

  @pytest.mark.parametrize(
    ("own", "pointer", "link", "method", "answer"),
    [
      (True, True, False, None, ("pointer", "uncategorize")),
      (False, True, False, None, ("pointer", "uncategorize")),
      # Uncategorize would reverse the independent verifikat: the link comes off instead.
      (False, True, False, "auto_exact", ("reconciliation", "unlink")),
      (False, False, True, "manual", ("link", "unlink")),
      # A samlingsverifikat: no pointer to undo, no link to take off (LINK_IS_BOOKING).
      (False, False, True, None, ("link", "reverse_voucher")),
    ],
  )
  async def test_says_how_each_refused_shape_opens_again_only_the_pointer_of_a_booking_is_undone_by_uncategorize(
    self, session: AsyncSession, company: UUID, world: World, own: bool, pointer: bool, link: bool, method: str | None, answer: tuple[str, str]
  ) -> None:
    je = await (world.booked_from() if own else world.entry())
    if link:
      await world.link(je)
    row = {"id": world.tx_id, "journal_entry_id": je if pointer else None, "reconciliation_method": method}
    decision = await decide_bank_row_rebooking(session, company, row, replace=False)
    assert decision["outcome"] == "refuse"
    assert (decision["via"], decision["undo"]) == answer

  async def test_lets_a_row_through_whose_pointer_names_a_reversed_verifikat(self, session: AsyncSession, company: UUID, world: World) -> None:
    old = await world.booked_from("reversed")
    assert await decide_bank_row_rebooking(session, company, world.pointing_at(old), replace=False) == {"outcome": "open"}

  async def test_refuses_a_corrected_row_as_a_link_even_when_asked_only_a_storno_of_the_correction_opens_it(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    old = await world.booked_from("reversed", number=12)
    correction = await world.correction_of(old, number=13)
    assert await decide_bank_row_rebooking(session, company, world.pointing_at(old), replace=True) == refused("link", correction, "A13", "reverse_voucher")

  async def test_refuses_a_row_only_a_posted_verifikat_names_naming_it_and_opens_it_by_its_storno(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    first = await world.booked_from(number=31)  # booked from the row, never claimed
    assert await decide_bank_row_rebooking(session, company, world.tx, replace=True) == refused("named", first, "A31", "reverse_voucher")

  async def test_never_replaces_the_rows_own_categorization_while_another_posted_verifikat_names_the_row(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    # The #203 pairs as they stand: the second booking holds the pointer, the first still names the row. A storno of the
    # pointer's would leave the first.
    own = await world.booked_from(number=12)
    first = await world.booked_from(number=31)
    assert await decide_bank_row_rebooking(session, company, world.pointing_at(own), replace=True) == refused("named", first, "A31", "reverse_voucher")

  async def test_replaces_the_rows_own_categorization_when_it_is_the_only_verifikat_that_names_the_row(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    own = await world.booked_from()
    async with statements(session) as seen:
      assert await decide_bank_row_rebooking(session, company, world.pointing_at(own), replace=True) == {"outcome": "replace", "journalEntryId": own}
    assert len(_booked_from_reads(seen)) == 1

  async def test_fails_closed_when_the_booked_from_read_fails(self, session: AsyncSession, company: UUID, world: World) -> None:
    own = await world.booked_from()
    async with failing_statement(session, BOOKED_FROM, "timeout"):
      assert await decide_bank_row_rebooking(session, company, world.tx, replace=False) == READ_ERROR
      assert await decide_bank_row_rebooking(session, company, world.pointing_at(own), replace=True) == READ_ERROR

  async def test_fails_closed_on_a_read_error_and_never_offers_a_storno_then(self, session: AsyncSession, company: UUID, world: World) -> None:
    own = await world.booked_from()
    async with failing_statement(session, "FROM transaction_voucher_links", "timeout"):
      assert await decide_bank_row_rebooking(session, company, world.pointing_at(own), replace=True) == READ_ERROR


@pytest.mark.asyncio
class TestDecideBankRowRebookingById:
  async def row(self, world: World, **columns: Any) -> str:
    world.tx_id = str(await insert_transaction(world.session, world.company, world.user.id, amount=-800, **columns))
    return world.tx_id

  async def test_reads_the_row_with_its_links_and_asks_the_same_gate(self, session: AsyncSession, company: UUID, world: World) -> None:
    tx_id = await self.row(world)
    samling = await world.entry(number=40)
    await world.link(samling)
    assert await decide_bank_row_rebooking_by_id(session, company, tx_id, replace=False) == refused("link", samling, "A40", "reverse_voucher")

  @pytest.mark.parametrize("role", ["other", "clearing"])
  async def test_an_embedded_supplementary_link_counts_as_asked_about(self, session: AsyncSession, company: UUID, world: World, role: str) -> None:
    """No TS case: readNamingEntries skips every embedded link's verifikat whatever its role, so the correction of one
    booked from the row is not looked up. Without embedded links the same row is refused by it."""
    tx_id = await self.row(world)
    old = await world.booked_from("reversed", number=31)
    correction = await world.correction_of(old, number=40)
    await world.link(old, role)
    assert await decide_bank_row_rebooking_by_id(session, company, tx_id, replace=False) == {"outcome": "open", "currency": "SEK"}
    assert await decide_bank_row_rebooking(session, company, world.tx, replace=False) == refused("named", correction, "A40", "reverse_voucher")

  async def test_refuses_an_ignored_row(self, session: AsyncSession, company: UUID, world: World) -> None:
    tx_id = await self.row(world, is_ignored=True)
    assert await decide_bank_row_rebooking_by_id(session, company, tx_id, replace=False) == refused("ignored", None, None, "restore")

  async def test_answers_open_for_a_row_that_is_not_there_the_doors_own_write_refuses_it(self, session: AsyncSession, company: UUID, world: World) -> None:
    assert await decide_bank_row_rebooking_by_id(session, company, world.tx_id, replace=False) == {"outcome": "open"}
    # An open row that is there carries its currency, for a door that takes kronor rows only (no TS case).
    tx_id = await self.row(world, currency="EUR")
    assert await decide_bank_row_rebooking_by_id(session, company, tx_id, replace=False) == {"outcome": "open", "currency": "EUR"}
    assert await decide_bank_row_rebooking_by_id(session, uuid4(), tx_id, replace=False) == {"outcome": "open"}

  async def test_fails_closed_when_the_row_cannot_be_read(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with failing_statement(session, "FROM transactions", "timeout"):
      assert await decide_bank_row_rebooking_by_id(session, company, world.tx_id, replace=False) == READ_ERROR


class TestBankRowRefusalCode:
  @pytest.mark.parametrize("via", ["pointer", "link", "reconciliation", "named"])
  def test_answers_the_doors_own_code_for_a_row_booked_by(self, via: str) -> None:
    assert bank_row_refusal_code(refused(via, None, None, None), "DOOR_ALREADY_BOOKED") == "DOOR_ALREADY_BOOKED"

  def test_answers_one_code_for_an_ignored_row_on_every_door(self) -> None:
    assert bank_row_refusal_code(refused("ignored", None, None, None), "DOOR_ALREADY_BOOKED") == "BANK_ROW_IGNORED"

  def test_never_calls_a_failed_read_booked_the_row_may_be_free_and_the_answer_is_a_retry(self) -> None:
    assert bank_row_refusal_code(READ_ERROR, "DOOR_ALREADY_BOOKED") == "BANK_ROW_READ_FAILED"


@pytest.mark.asyncio
class TestReadNamedBankRows:
  async def test_names_the_first_posted_verifikat_booked_from_each_row_in_one_read_and_leaves_the_rest_out(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    tx_a, tx_b = world.tx_id, str(uuid4())
    await world.booked_from(number=9)
    first = await world.booked_from(number=5)
    async with statements(session) as seen:
      named = await read_named_bank_rows(session, company, [tx_a, tx_b, tx_a])
    assert named == {tx_a: {"journalEntryId": first, "voucher": "A5"}}
    assert len(_reads(seen, "journal_entries")) == len(_booked_from_reads(seen)) == 1

  async def test_reads_nothing_for_no_rows_and_fails_closed_when_the_read_fails(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with statements(session) as seen:
      assert await read_named_bank_rows(session, company, []) == {}
    assert seen == []
    async with failing_statement(session, BOOKED_FROM, "timeout"):
      assert await read_named_bank_rows(session, company, [world.tx_id]) == "read_error"
