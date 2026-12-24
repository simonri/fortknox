"""Port of tests/pg/bank-row-one-booking.pg.test.ts (14 with its parameters): one bank row, one booking, in the database
(20261101023500). Whatever a door does, a row a posted verifikat books through a voucher link takes no pointer at another
verifikat, and neither anchor names a verifikat that can be no bank row's movement. The application gate is
decide_bank_row_rebooking; these are the writes that get past it, a race or a door written tomorrow. The kept guard is
block_transaction_link_to_opening_balance; bank_row_posted_anchor is the read guard_bank_row_single_booking uses."""

from uuid import UUID

import pytest
from api.bookkeeping.journal_rpc import delete_last_voucher
from api.tests.banking.pg_world import rows, scalar
from api.tests.fixtures.bank_row_shapes import DATE, Books, books, link, reverse
from api.tests.fixtures.pg import Line, as_user, insert_posted_journal_entry, insert_transaction, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINES = (Line("1930", debit_amount=700), Line("3001", credit_amount=700))
NOT_A_MOVEMENT = "Cannot link a bank transaction"


async def bank_entry(session: AsyncSession, b: Books, *, source_type: str = "manual", voucher_number: int = 0, correction_of: UUID | None = None) -> UUID:
  return await insert_posted_journal_entry(
    session, b.seeded, voucher_number=voucher_number, lines=LINES, entry_date=DATE, source_type=source_type, correction_of_id=correction_of
  )


async def row(session: AsyncSession, b: Books, entry_id: UUID | None = None) -> UUID:
  return await insert_transaction(session, b.company_id, b.user_id, transaction_date=DATE, amount=700, cash_account_id=b.cash, journal_entry_id=entry_id)


async def point(session: AsyncSession, tx: UUID, entry_id: UUID | None) -> None:
  await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"t": tx, "e": entry_id})


async def pointer(session: AsyncSession, tx: UUID) -> UUID | None:
  return await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = :t", t=tx)


class TestAPointerOnARowBookedThroughAVoucherLink:
  async def test_is_refused_when_a_posted_bank_line_link_names_another_verifikat(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await row(session, b)
    await link(session, b, tx, await bank_entry(session, b), 700)
    other = await bank_entry(session, b)
    async with refused(session, "already booked on verifikat"):
      await point(session, tx, other)

  async def test_is_allowed_on_the_verifikat_the_link_names_a_bulk_booking_of_one_row_writes_both(self, session: AsyncSession) -> None:
    b = await books(session)
    entry = await bank_entry(session, b)
    tx = await row(session, b)
    await link(session, b, tx, entry, 700)
    await point(session, tx, entry)
    assert await pointer(session, tx) == entry

  async def test_is_allowed_once_the_linked_verifikat_is_no_longer_posted_a_correction_moves_the_pointer_first(self, session: AsyncSession) -> None:
    b = await books(session)
    reversed_entry = await bank_entry(session, b)
    tx = await row(session, b)
    await link(session, b, tx, reversed_entry, 700)
    await reverse(session, reversed_entry)
    other = await bank_entry(session, b)
    await point(session, tx, other)
    assert await pointer(session, tx) == other

  async def test_is_allowed_beside_a_supplementary_link_a_residual_is_no_booking_of_the_row(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await row(session, b)
    await link(session, b, tx, await bank_entry(session, b), 700, "other")
    other = await bank_entry(session, b)
    await point(session, tx, other)
    assert await pointer(session, tx) == other

  async def test_lets_delete_last_voucher_take_a_row_back_from_a_correction_it_moves_the_pointer_before_the_link(self, session: AsyncSession) -> None:
    b = await books(session)
    original = await bank_entry(session, b, voucher_number=1)
    correction = await bank_entry(session, b, voucher_number=2, correction_of=original)
    tx = await row(session, b, correction)
    await link(session, b, tx, correction, 700)

    async with as_user(session, b.user_id, b.company_id):
      await delete_last_voucher(session, b.company_id, correction)

    anchors = await rows(
      session,
      """SELECT t.journal_entry_id AS pointer, l.journal_entry_id AS link
         FROM transactions t JOIN transaction_voucher_links l ON l.transaction_id = t.id WHERE t.id = :t""",
      t=tx,
    )
    assert anchors == [{"pointer": original, "link": original}]

  async def test_never_stops_a_release_the_pointer_may_always_go(self, session: AsyncSession) -> None:
    b = await books(session)
    tx = await row(session, b, await bank_entry(session, b))
    await link(session, b, tx, await bank_entry(session, b), 700)
    await point(session, tx, None)
    assert await pointer(session, tx) is None


async def anchor(session: AsyncSession, company_id: UUID, tx: UUID, entry_id: UUID | None) -> UUID | None:
  return await scalar(session, "SELECT public.bank_row_posted_anchor(:c, :t, CAST(:e AS uuid))", c=company_id, t=tx, e=entry_id)


class TestBankRowPostedAnchor:
  async def test_names_the_pointer_a_posted_bank_line_link_and_nothing_for_a_free_row(self, session: AsyncSession) -> None:
    b = await books(session)
    on_pointer = await bank_entry(session, b)
    on_link = await bank_entry(session, b)
    assert await anchor(session, b.company_id, await row(session, b), None) is None

    linked = await row(session, b)
    await link(session, b, linked, on_link, 700)
    assert await anchor(session, b.company_id, linked, None) == on_link

    pointed = await row(session, b)
    await point(session, pointed, on_pointer)
    assert await anchor(session, b.company_id, pointed, on_pointer) == on_pointer

  async def test_does_not_read_a_verifikat_no_longer_posted_or_a_supplementary_link_as_a_booking(self, session: AsyncSession) -> None:
    b = await books(session)
    reversed_entry = await bank_entry(session, b)
    await reverse(session, reversed_entry)
    tx = await row(session, b)
    await link(session, b, tx, await bank_entry(session, b), 700, "other")
    assert await anchor(session, b.company_id, tx, reversed_entry) is None

  async def test_reads_inside_the_company_it_is_asked_about(self, session: AsyncSession) -> None:
    b = await books(session)
    other = await books(session)
    entry = await bank_entry(session, b)
    tx = await row(session, b)
    await link(session, b, tx, entry, 700)
    assert await anchor(session, other.company_id, tx, entry) is None
    assert await anchor(session, b.company_id, tx, entry) == entry


class TestWhatCanBeABankRowsMovement:
  @pytest.mark.parametrize("source_type", ["storno", "opening_balance"])
  async def test_refuses_a_pointer_at_a(self, session: AsyncSession, source_type: str) -> None:
    b = await books(session)
    tx = await row(session, b)
    entry = await bank_entry(session, b, source_type=source_type)
    async with refused(session, NOT_A_MOVEMENT):
      await point(session, tx, entry)

  @pytest.mark.parametrize("source_type", ["storno", "opening_balance"])
  async def test_refuses_a_voucher_link_to_a(self, session: AsyncSession, source_type: str) -> None:
    b = await books(session)
    tx = await row(session, b)
    entry = await bank_entry(session, b, source_type=source_type)
    async with refused(session, NOT_A_MOVEMENT):
      await link(session, b, tx, entry, 700)

  async def test_leaves_an_old_link_alone_the_guard_fires_when_the_anchor_changes(self, session: AsyncSession) -> None:
    b = await books(session)
    entry = await bank_entry(session, b)
    tx = await row(session, b, entry)
    await session.execute(text("UPDATE transactions SET is_business = true WHERE id = :t"), {"t": tx})
    assert await rows(session, "SELECT is_business, journal_entry_id FROM transactions WHERE id = :t", t=tx) == [
      {"is_business": True, "journal_entry_id": entry}
    ]
