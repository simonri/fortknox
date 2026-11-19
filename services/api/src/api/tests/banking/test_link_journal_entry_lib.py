"""Port of src/lib/transactions/__tests__/link-journal-entry.test.ts (10): has_live_journal_entry_link and the
junction-row guard of link_transaction_to_journal_entry (api.transactions.link_journal_entry, ported early by
banking.api.02).

The TS queued each Supabase answer; here the transaction, verifikat and junction rows are database rows. A read
error is a lookup the database refuses (an id that is no uuid), and a refused transactions UPDATE is a BEFORE trigger
raising the queued SQLSTATE.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_transaction, refuse, replica
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.link_journal_entry import has_live_journal_entry_link, link_transaction_to_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def entry(session: AsyncSession, company: UUID, user: User, *, status: str = "posted", voucher_number: int = 1) -> UUID:
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id)
  je, _ = await insert_entry(session, company, user.id, period, [("1930", 0, 800), ("6110", 800, 0)], status=status, voucher_number=voucher_number)
  return je


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  """The TS's `base` row: an unbooked -800 SEK outgoing row on 2026-06-11."""
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=-800, tx_date=date(2026, 6, 11), **columns)


async def link_row(session: AsyncSession, company: UUID, user: User, tx_id: UUID, je: UUID, role: str) -> None:
  async with replica(session):
    await session.execute(
      text("""
        INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
        VALUES (:u, :c, :t, :je, -800, :role)
      """),
      {"u": user.id, "c": company, "t": tx_id, "je": je, "role": role},
    )


async def count(session: AsyncSession, table: str) -> int:
  return int((await session.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one())


class TestHasLiveJournalEntryLink:
  async def test_returns_false_for_a_null_undefined_pointer_without_querying(self, session: AsyncSession, company: UUID) -> None:
    assert await has_live_journal_entry_link(session, company, None) is False
    assert await has_live_journal_entry_link(session, company, "") is False

  async def test_returns_true_when_the_entry_is_posted_a_live_link(self, session: AsyncSession, company: UUID, user: User) -> None:
    je = await entry(session, company, user)
    assert await has_live_journal_entry_link(session, company, je) is True

  async def test_returns_false_when_the_entry_is_reversed_stale_link_988(self, session: AsyncSession, company: UUID, user: User) -> None:
    je = await entry(session, company, user)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": je})
    assert await has_live_journal_entry_link(session, company, je) is False

  async def test_returns_false_when_the_entry_is_cancelled(self, session: AsyncSession, company: UUID, user: User) -> None:
    je = await entry(session, company, user)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": je})
    assert await has_live_journal_entry_link(session, company, je) is False

  async def test_returns_false_when_the_referenced_entry_row_is_missing(self, session: AsyncSession, company: UUID) -> None:
    assert await has_live_journal_entry_link(session, company, uuid4()) is False

  async def test_fails_closed_returns_true_on_a_read_error_so_a_live_link_is_never_clobbered(self, session: AsyncSession, company: UUID) -> None:
    # The TS's queued `{ error: { message: 'statement timeout' } }`: a lookup the database refuses.
    assert await has_live_journal_entry_link(session, company, "je-1") is True


class TestJunctionRowGuard:
  @pytest.mark.parametrize("code", ["PT409", "XX000"])
  async def test_returns_the_correct_failure_before_any_payment_effects(self, session: AsyncSession, company: UUID, user: User, code: str) -> None:
    t = await tx(session, company, user)
    je = await entry(session, company, user)
    payments, log = await count(session, "invoice_payments"), await count(session, "payment_match_log")
    async with refuse(session, "transactions", "UPDATE", message="bank link rejected", errcode=code):
      outcome = await link_transaction_to_journal_entry(session, user.id, company, {"transactionId": str(t), "journalEntryId": str(je)})
    assert outcome["ok"] is False
    assert outcome["code"] == ("CONFLICT" if code == "PT409" else "LINK_TX_DB_ERROR")
    # The refused link was the only write: no payment row, no match-log row.
    assert (await count(session, "invoice_payments"), await count(session, "payment_match_log")) == (payments, log)
    assert (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :id"), {"id": t})).scalar() is None

  async def test_names_a_voucher_that_books_the_bank_ledger_the_wrong_way_instead_of_a_generic_conflict(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user)
    je = await entry(session, company, user)
    async with refuse(session, "transactions", "UPDATE", message="BANK_ANCHOR_SETTLEMENT_CHANGED", errcode="PT409"):
      outcome = await link_transaction_to_journal_entry(session, user.id, company, {"transactionId": str(t), "journalEntryId": str(je)})
    assert outcome["ok"] is False
    assert outcome["code"] == "BANK_ANCHOR_SETTLEMENT_CHANGED"

  async def test_refuses_a_transaction_anchored_through_a_bank_line_junction_row_even_though_the_pointer_is_null(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user)
    split_a = await entry(session, company, user, voucher_number=1)
    other = await entry(session, company, user, voucher_number=2)
    await link_row(session, company, user, t, split_a, "bank_line")
    outcome = await link_transaction_to_journal_entry(session, user.id, company, {"transactionId": str(t), "journalEntryId": str(other)})
    assert outcome == {"ok": False, "code": "LINK_TX_TX_ALREADY_LINKED", "details": {"existingJournalEntryId": str(split_a)}}
    # No transactions update ran: the pointer is still NULL.
    assert (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :id"), {"id": t})).scalar() is None

  async def test_lets_a_residual_booking_s_other_row_through_the_row_must_stay_re_linkable_after_a_storno_of_its_main_verifikat(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user)
    residual = await entry(session, company, user)
    await link_row(session, company, user, t, residual, "other")
    # The verifikat lookup that follows the guard finds nothing (the TS's queued 'not found').
    outcome = await link_transaction_to_journal_entry(session, user.id, company, {"transactionId": str(t), "journalEntryId": str(uuid4())})
    assert outcome["ok"] is False
    assert outcome["code"] != "LINK_TX_TX_ALREADY_LINKED"
    assert outcome["code"] == "LINK_TX_JE_NOT_FOUND"
