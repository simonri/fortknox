"""Port of tests/pg/delete-last-voucher-storno-bank-row.pg.test.ts (20261031220000): a bank row is booked (A1), un-booked
(storno A2, the row released by the uncategorize route), and the user deletes A2 as the last voucher to undo the
un-booking. A1 comes back as posted; before the migration its row stayed released and asked to be booked again, which
books the money twice.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.tests.banking.pg_world import rows
from api.tests.bookkeeping.voucher_chain import delete_last, register_effects, status_of, storno_of
from api.tests.fixtures.pg import Line, Seeded, insert_posted_bank_journal_entry, insert_posted_journal_entry, insert_transaction, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BANK_OUT = (Line("1930", credit_amount=100), Line("2999", debit_amount=100))


async def row_state(session: AsyncSession, transaction_id: UUID) -> dict[str, Any]:
  [row] = await rows(session, "SELECT journal_entry_id, is_business, category, is_ignored FROM transactions WHERE id = :id", id=transaction_id)
  return row


async def book_row(session: AsyncSession, transaction_id: UUID, entry_id: UUID) -> None:
  await session.execute(
    text("UPDATE transactions SET journal_entry_id = :entry, is_business = true, category = 'expense_office' WHERE id = :id"),
    {"entry": entry_id, "id": transaction_id},
  )


@dataclass(frozen=True, slots=True)
class Unbooked:
  s: Seeded
  tx_id: UUID
  original_id: UUID
  storno_id: UUID


async def booked_then_unbooked(session: AsyncSession, *, ignore_after: bool = False) -> Unbooked:
  """Booked from the bank row (A1), then un-booked (A2) the way the uncategorize route leaves it."""
  s = await seed_company(session)
  tx_id = await insert_transaction(session, s.company_id, s.user_id, amount=-100)
  original_id = await insert_posted_bank_journal_entry(session, s, transaction_id=tx_id, voucher_number=1, lines=BANK_OUT)
  await book_row(session, tx_id, original_id)
  storno_id = await storno_of(session, s, original_id, 2)
  await session.execute(
    text("UPDATE transactions SET journal_entry_id = NULL, is_business = NULL, category = NULL, is_ignored = :ignored WHERE id = :id"),
    {"id": tx_id, "ignored": ignore_after},
  )
  return Unbooked(s, tx_id, original_id, storno_id)


class TestDeletingAStornoOfABankVerifikat:
  async def test_brings_the_bank_row_back_with_its_verifikat_and_names_it_in_the_audit_snapshot(self, session: AsyncSession) -> None:
    b = await booked_then_unbooked(session)

    await delete_last(session, b.s, b.storno_id)

    assert (await status_of(session, b.original_id), await status_of(session, b.storno_id)) == ("posted", None)
    assert await row_state(session, b.tx_id) == {
      "journal_entry_id": b.original_id,
      "is_business": True,
      "category": "uncategorized",
      "is_ignored": False,
    }
    assert (await register_effects(session, b.storno_id))["reanchored_transaction_id"] == str(b.tx_id)

  async def test_leaves_a_row_the_user_ignored_after_un_booking_as_the_user_left_it(self, session: AsyncSession) -> None:
    b = await booked_then_unbooked(session, ignore_after=True)

    await delete_last(session, b.s, b.storno_id)

    assert await status_of(session, b.original_id) == "posted"
    row = await row_state(session, b.tx_id)
    assert (row["journal_entry_id"], row["is_ignored"]) == (None, True)

  async def test_refuses_when_the_row_was_booked_again_on_another_verifikat(self, session: AsyncSession) -> None:
    b = await booked_then_unbooked(session)
    # Booked again in another series, so the storno is still the last A voucher.
    rebook_id = await insert_posted_bank_journal_entry(session, b.s, transaction_id=b.tx_id, voucher_series="B", voucher_number=1, lines=BANK_OUT)
    await book_row(session, b.tx_id, rebook_id)

    with pytest.raises(RpcError, match="bokförd igen"):
      await delete_last(session, b.s, b.storno_id)

    assert (await status_of(session, b.storno_id), await status_of(session, b.original_id)) == ("posted", "reversed")
    assert (await row_state(session, b.tx_id))["journal_entry_id"] == rebook_id

  async def test_deletes_a_storno_of_a_non_bank_verifikat_exactly_as_before(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    storno_id = await storno_of(session, s, original_id, 2)

    await delete_last(session, s, storno_id)

    assert (await status_of(session, original_id), await status_of(session, storno_id)) == ("posted", None)
