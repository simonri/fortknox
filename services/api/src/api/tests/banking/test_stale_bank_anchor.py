"""src/lib/transactions/__tests__/stale-bank-anchor.test.ts on real rows (api.transactions.stale_bank_anchor, PH 214):
which booked rows are hand-made rows whose verifikat books no bank line, the one booked shape that may be ignored."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.reconciliation.rows import L, bank_lines, cash_account, entry, failing_statements, junction, reverse, supplier_invoice, transaction
from api.transactions.stale_bank_anchor import find_stale_bank_anchors
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ON = date(2026, 6, 1)
# A sale booked on the clearing account: nothing on 1930.
SALE_LINES = (L("1580", debit_amount=4277), L("3001", credit_amount=4277))


async def sale(session: AsyncSession, lines: Any = SALE_LINES) -> tuple[Seeded, UUID, dict[str, Any]]:
  """A company with 1930 as its one SEK account and a deposit typed in by hand and booked with `lines` (PH 214). The
  pointer is on the row passed in only: today's bank-anchor guard refuses to store it."""
  s = await seed_company(session)
  await cash_account(session, s.company_id, "1930", is_primary=True)
  je = await entry(session, s, 1, lines, on=ON)
  tx = await transaction(session, s, 4277, ON)
  row = {
    "id": str(tx),
    "journal_entry_id": str(je),
    "cash_account_id": None,
    "currency": "SEK",
    "amount": 4277,
    "bank_connection_id": None,
    "import_source": None,
    "invoice_id": None,
    "supplier_invoice_id": None,
  }
  return s, tx, row


class TestFindStaleBankAnchors:
  async def test_finds_a_hand_made_deposit_whose_posted_verifikat_has_no_line_on_the_bank_account(self, session: AsyncSession) -> None:
    s, tx, row = await sale(session)
    assert await find_stale_bank_anchors(session, s.company_id, [row]) == {str(tx)}

  async def test_leaves_a_normal_booking_alone_the_verifikat_debits_the_bank_account_for_a_deposit(self, session: AsyncSession) -> None:
    s, _, row = await sale(session, bank_lines(4277))
    assert await find_stale_bank_anchors(session, s.company_id, [row]) == set()

  async def test_counts_a_line_on_the_bank_account_in_the_wrong_direction_as_no_bank_line_as_the_guard_does(self, session: AsyncSession) -> None:
    s, tx, row = await sale(session, bank_lines(-4277))
    assert await find_stale_bank_anchors(session, s.company_id, [row]) == {str(tx)}

  async def test_never_offers_a_bank_feed_or_bank_file_row_money_moved_there(self, session: AsyncSession) -> None:
    s, _, row = await sale(session)
    rows = [{**row, "bank_connection_id": "conn-1"}, {**row, "import_source": "camt053"}]
    assert await find_stale_bank_anchors(session, s.company_id, rows) == set()

  async def test_never_offers_a_row_matched_to_an_invoice_or_one_with_no_pointer(self, session: AsyncSession) -> None:
    s, _, row = await sale(session)
    rows = [{**row, "invoice_id": "inv-1"}, {**row, "supplier_invoice_id": "sinv-1"}, {**row, "journal_entry_id": None}]
    assert await find_stale_bank_anchors(session, s.company_id, rows) == set()

  async def test_leaves_a_row_whose_verifikat_is_reversed_storno_already_released_it(self, session: AsyncSession) -> None:
    s, _, row = await sale(session)
    await reverse(session, s, UUID(row["journal_entry_id"]), 2, SALE_LINES[::-1])
    assert await find_stale_bank_anchors(session, s.company_id, [row]) == set()

  async def test_leaves_a_row_that_a_voucher_link_or_a_payment_also_anchors(self, session: AsyncSession) -> None:
    s, tx, row = await sale(session)
    other = await entry(session, s, 2, bank_lines(4277), on=ON)
    await junction(session, s, tx, other, 4277)
    paid = await transaction(session, s, 4277, ON)
    unanchored = await transaction(session, s, 4277, ON)
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (supplier_invoice_id, payment_date, amount, transaction_id, user_id, company_id)
        VALUES (:invoice, :on, 4277, :tx, :u, :c)
      """),
      {"invoice": await supplier_invoice(session, s, 4277), "on": ON, "tx": paid, "u": s.user_id, "c": s.company_id},
    )
    rows = [row, {**row, "id": str(paid)}, {**row, "id": str(unanchored)}]
    assert await find_stale_bank_anchors(session, s.company_id, rows) == {str(unanchored)}

  @pytest.mark.parametrize("read", ["FROM journal_entries", "FROM journal_entry_lines", "FROM transaction_voucher_links"])
  async def test_offers_nothing_when_a_read_fails(self, session: AsyncSession, read: str) -> None:
    s, _, row = await sale(session)
    async with failing_statements(session, read, "db down", "57014"):
      assert await find_stale_bank_anchors(session, s.company_id, [row]) == set()
