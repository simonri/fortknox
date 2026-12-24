"""Port of tests/pg/transactions-is-booked.pg.test.ts (8 with its parameters). public.is_booked(transactions) was the
PostgREST computed column that exposed is_transaction_booked on the row, so a cursor-paginated list could filter on
"anchored to a verifikat" server-side; Fortknox has no PostgREST and never created it. Its two readers stand in: booked_filter
(api.transactions.unbooked), the list filter, and the transactions page's is_booked column (api.transactions.page_reads).

A bank row is booked when it is anchored to ANY verifikat: the pointer, a bank_line transaction_voucher_links row, an
invoice_payments row or a supplier_invoice_payments row. Both readers must agree with is_transaction_booked on every one."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.banking.pg_world import rows, scalar
from api.tests.banking.test_pg_transaction_voucher_links import insert_customer, insert_invoice, insert_supplier, insert_supplier_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_cash_account, insert_posted_journal_entry, insert_transaction, seed_company
from api.transactions.page_reads import _TRANSACTION_WINDOW_SELECT
from api.transactions.unbooked import booked_filter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ON = date(2026, 6, 1)


@dataclass
class World:
  session: AsyncSession
  s: Seeded
  tx: UUID
  entry: UUID

  async def write(self, sql: str, **params: Any) -> None:
    await self.session.execute(text(sql), {"c": self.s.company_id, "u": self.s.user_id, "t": self.tx, "e": self.entry, **params})

  async def verdicts(self) -> dict[str, bool]:
    [verdict] = await rows(
      self.session,
      f"""SELECT {booked_filter("t")} AS filter, page.is_booked AS page_column, public.is_transaction_booked(t.id) AS rule
          FROM transactions t JOIN (SELECT {_TRANSACTION_WINDOW_SELECT} FROM transactions t WHERE t.id = :t) page ON page.id = t.id""",
      t=self.tx,
    )
    return verdict


async def pointer(w: World) -> None:
  await w.write("UPDATE transactions SET journal_entry_id = :e WHERE id = :t AND company_id = :c AND user_id = :u")


async def voucher_link(w: World, role: str) -> None:
  await w.write(
    """INSERT INTO transaction_voucher_links (company_id, user_id, transaction_id, journal_entry_id, allocated_amount, role)
       VALUES (:c, :u, :t, :e, -25, :role)""",
    role=role,
  )


async def bank_line_link(w: World) -> None:
  await voucher_link(w, "bank_line")


async def invoice_payment(w: World) -> None:
  invoice = await insert_invoice(w.session, w.s, await insert_customer(w.session, w.s), 25)
  await w.write(
    """INSERT INTO invoice_payments (company_id, user_id, transaction_id, journal_entry_id, invoice_id, payment_date, amount, currency)
       VALUES (:c, :u, :t, :e, :invoice, '2026-06-01', 12.5, 'SEK')""",
    invoice=invoice,
  )


async def supplier_invoice_payment(w: World) -> None:
  invoice = await insert_supplier_invoice(w.session, w.s, await insert_supplier(w.session, w.s), 25)
  await w.write(
    """INSERT INTO supplier_invoice_payments
         (company_id, user_id, transaction_id, journal_entry_id, supplier_invoice_id, payment_date, amount, currency)
       VALUES (:c, :u, :t, :e, :invoice, '2026-06-01', 12.5, 'SEK')""",
    invoice=invoice,
  )


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  s = await seed_company(session)
  cash = await insert_cash_account(session, s.company_id, "1931")
  tx = await insert_transaction(session, s.company_id, s.user_id, amount=-25, transaction_date=ON, cash_account_id=cash)
  entry = await insert_posted_journal_entry(session, s, voucher_number=0, entry_date=ON, lines=(Line("1931", credit_amount=25), Line("2999", debit_amount=25)))
  return World(session, s, tx, entry)


class TestIsBooked:
  async def test_is_false_for_a_row_anchored_to_nothing(self, w: World) -> None:
    assert await w.verdicts() == {"filter": False, "page_column": False, "rule": False}

  @pytest.mark.parametrize("anchor", [pointer, bank_line_link, invoice_payment, supplier_invoice_payment])
  async def test_is_true_for_a_row_anchored_by_it_agreeing_with_is_transaction_booked(self, w: World, anchor: Callable[[World], Awaitable[None]]) -> None:
    await anchor(w)
    assert await w.verdicts() == {"filter": True, "page_column": True, "rule": True}

  async def test_is_false_for_a_row_with_only_a_clearing_link_a_supplementary_link_books_no_bank_amount(self, w: World) -> None:
    await voucher_link(w, "clearing")
    assert await w.verdicts() == {"filter": False, "page_column": False, "rule": False}

  async def test_filters_a_list_server_side_the_work_queue_keeps_only_the_unanchored_row(self, w: World) -> None:
    other = await insert_transaction(w.session, w.s.company_id, w.s.user_id, amount=40, transaction_date=date(2026, 6, 2))
    await bank_line_link(w)
    listed = await rows(w.session, f"SELECT t.id FROM transactions t WHERE t.company_id = :c AND NOT {booked_filter('t')} ORDER BY t.id", c=w.s.company_id)
    assert [r["id"] for r in listed] == [other]

  async def test_is_stable(self, session: AsyncSession) -> None:
    """The computed column's empty search_path and its EXECUTE grants to PostgREST's roles have no counterpart."""
    volatility = await scalar(
      session, "SELECT provolatile::text FROM pg_proc WHERE proname = 'is_transaction_booked' AND pronamespace = 'public'::regnamespace"
    )
    assert volatility == "s"
