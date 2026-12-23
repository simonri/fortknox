"""Port of tests/pg/bank-match-lines-booked-ore.pg.test.ts: a bank row matched to a SEK customer invoice with the
person's own rows (the match dialog's grid, the v1 route's `lines`), for an invoice whose own verifikat booked the
öresavrundning: 1510 at the rounded "Att betala" and the öre on 3740.

Rows that clear what 1510 carries settle the invoice in full; rows that would close it with öre left on 1510 are refused
(INVOICE_PAID_ORE_LEFT) with nothing written, the rule Markera som betald and the other settlement doors keep. Part
payments and invoices whose 1510 carries the remainder are matched as before. The judge is the ledger itself: 1510 over
the invoice's verifikat, summed from journal_entry_lines, against the kundreskontra.

The door is api.invoices.service.book_customer_bank_match, invoicing's (invoicing.api.22) and a stub here, so every case
is needs_stub (PLAN 4.10) with its full scenario.
"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.logger import create_logger
from api.invoices.service import book_customer_bank_match
from api.tests.fixtures.bank_row_shapes import Books, books
from api.tests.fixtures.pg import insert_transaction, scalar
from api.tests.integrity.test_pg_mark_paid_lines_booked_ore import Row, exact, invoice_row, matches, rounded_down, rounded_up
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.invoices.service.book_customer_bank_match")]

PAID_ON = date(2026, 3, 20)
D = Decimal


async def company_books(session: AsyncSession) -> Books:
  b = await books(session)
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered)
      VALUES (:u, :c, 'aktiebolag', 'accrual', true) ON CONFLICT (company_id) DO NOTHING
    """),
    {"u": b.user_id, "c": b.company_id},
  )
  return b


async def match(session: AsyncSession, b: Books, invoice_id: Any, bank_amount: Decimal | int, lines: list[Row]) -> dict[str, Any]:
  transaction_id = await insert_transaction(
    session, b.company_id, b.user_id, amount=bank_amount, transaction_date=PAID_ON, description="Inbetalning", cash_account_id=b.cash
  )
  ctx = SimpleNamespace(session=session, company_id=b.company_id, user_id=b.user_id, log=create_logger("test/bank-match"))
  args = {
    "transactionId": str(transaction_id),
    "invoiceId": str(invoice_id),
    "customLines": [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in lines],
    "overrideVia": "pg_real",
  }
  return await run_with_actor(CommitActor("user"), lambda: book_customer_bank_match(ctx, args))


async def ledger(session: AsyncSession, invoice_id: Any, issue_id: UUID, account: str) -> Decimal:
  """Debit less credit on `account` over the issue verifikat and every payment verifikat of the invoice."""
  balance: Decimal = await scalar(
    session,
    """
    SELECT COALESCE(SUM(l.debit_amount - l.credit_amount), 0)
      FROM journal_entry_lines l
      JOIN journal_entries e ON e.id = l.journal_entry_id
     WHERE l.account_number = :account AND e.status = 'posted'
       AND (l.journal_entry_id = :issue
            OR l.journal_entry_id IN (SELECT journal_entry_id FROM invoice_payments WHERE invoice_id = :invoice))
    """,
    invoice=UUID(str(invoice_id)),
    issue=issue_id,
    account=account,
  )
  return balance


async def written(session: AsyncSession, b: Books, invoice_id: Any) -> dict[str, int]:
  i = UUID(str(invoice_id))
  return {
    "vouchers": await scalar(
      session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_id = :i AND status = 'posted'", c=b.company_id, i=i
    ),
    "paymentRows": await scalar(session, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :i", i=i),
  }


SETTLED = {"ok": True, "invoiceStatus": "paid", "remainingAmount": 0}


class TestABankMatchWithOwnRowsTheInvoiceVerifikatHavingBookedTheOre:
  async def test_rounded_up_rows_at_the_reskontra_figure_are_refused_with_nothing_written(self, session: AsyncSession) -> None:
    b = await company_books(session)
    row, issue_id = await rounded_up(session, b)

    outcome = await match(session, b, row["id"], 1000, [("1930", 1000, 0), ("1510", 0, D("999.75")), ("3740", 0, D("0.25"))])

    assert matches(outcome, {"ok": False, "code": "INVOICE_PAID_ORE_LEFT", "details": {"carried": 1000, "cleared": D("999.75"), "left": D("0.25")}})
    assert await written(session, b, row["id"]) == {"vouchers": 0, "paymentRows": 0}
    assert await invoice_row(session, row["id"]) == {"status": "sent", "paid": 0, "remaining": D("999.75")}
    assert await ledger(session, row["id"], issue_id, "1510") == 1000

  async def test_rounded_up_the_rows_the_preview_proposes_clear_the_1000(self, session: AsyncSession) -> None:
    """1510 and the reskontra both end at zero."""
    b = await company_books(session)
    row, issue_id = await rounded_up(session, b)

    outcome = await match(session, b, row["id"], 1000, [("1930", 1000, 0), ("1510", 0, 1000)])

    assert matches(outcome, SETTLED)
    assert await invoice_row(session, row["id"]) == {"status": "paid", "paid": D("999.75"), "remaining": 0}
    assert await ledger(session, row["id"], issue_id, "1510") == 0
    assert await ledger(session, row["id"], issue_id, "3740") == D("-0.25")

  async def test_rounded_up_the_exact_total_paid_1510_gives_up_1000_and_3740_takes_the_ore_back(self, session: AsyncSession) -> None:
    b = await company_books(session)
    row, issue_id = await rounded_up(session, b)

    outcome = await match(session, b, row["id"], D("999.75"), [("1930", D("999.75"), 0), ("3740", D("0.25"), 0), ("1510", 0, 1000)])

    assert matches(outcome, SETTLED)
    assert await ledger(session, row["id"], issue_id, "1510") == 0
    assert await ledger(session, row["id"], issue_id, "3740") == 0
    assert await ledger(session, row["id"], issue_id, "1930") == D("999.75")

  async def test_rounded_down_rows_that_credit_1510_the_ore_total_are_refused_rows_that_clear_the_1000_settle_it(self, session: AsyncSession) -> None:
    b = await company_books(session)
    row, issue_id = await rounded_down(session, b)

    refused = await match(session, b, row["id"], 1000, [("1930", 1000, 0), ("3740", D("0.4"), 0), ("1510", 0, D("1000.4"))])
    assert matches(refused, {"ok": False, "code": "INVOICE_PAID_ORE_LEFT", "details": {"carried": 1000, "cleared": D("1000.4"), "left": D("-0.4")}})
    assert await written(session, b, row["id"]) == {"vouchers": 0, "paymentRows": 0}

    settled = await match(session, b, row["id"], 1000, [("1930", 1000, 0), ("1510", 0, 1000)])
    assert matches(settled, SETTLED)
    assert await invoice_row(session, row["id"]) == {"status": "paid", "paid": D("1000.4"), "remaining": 0}
    assert await ledger(session, row["id"], issue_id, "1510") == 0
    assert await ledger(session, row["id"], issue_id, "3740") == D("0.4")

  async def test_rounded_up_paid_in_two_the_last_match_must_clear_what_1510_carries(self, session: AsyncSession) -> None:
    b = await company_books(session)
    row, issue_id = await rounded_up(session, b)
    first = await match(session, b, row["id"], 500, [("1930", 500, 0), ("1510", 0, 500)])
    assert matches(first, {"ok": True, "invoiceStatus": "partially_paid", "remainingAmount": D("499.75")})

    refused = await match(session, b, row["id"], D("499.75"), [("1930", D("499.75"), 0), ("1510", 0, D("499.75"))])
    assert matches(refused, {"ok": False, "code": "INVOICE_PAID_ORE_LEFT", "details": {"carried": 500, "cleared": D("499.75"), "left": D("0.25")}})
    assert await written(session, b, row["id"]) == {"vouchers": 1, "paymentRows": 1}

    settled = await match(session, b, row["id"], D("499.75"), [("1930", D("499.75"), 0), ("3740", D("0.25"), 0), ("1510", 0, 500)])
    assert matches(settled, SETTLED)
    assert await invoice_row(session, row["id"]) == {"status": "paid", "paid": D("999.75"), "remaining": 0}
    assert await ledger(session, row["id"], issue_id, "1510") == 0
    assert await ledger(session, row["id"], issue_id, "3740") == 0

  async def test_a_part_payment_is_matched_as_before(self, session: AsyncSession) -> None:
    b = await company_books(session)
    row, issue_id = await rounded_up(session, b)

    outcome = await match(session, b, row["id"], 500, [("1930", 500, 0), ("1510", 0, 500)])

    assert matches(outcome, {"ok": True, "invoiceStatus": "partially_paid", "remainingAmount": D("499.75")})
    assert await ledger(session, row["id"], issue_id, "1510") == 500

  async def test_an_invoice_whose_1510_carries_its_total_is_matched_on_the_same_rows_as_before(self, session: AsyncSession) -> None:
    b = await company_books(session)
    row, issue_id = await exact(session, b)

    outcome = await match(session, b, row["id"], 1000, [("1930", 1000, 0), ("1510", 0, D("999.75")), ("3740", 0, D("0.25"))])

    assert matches(outcome, SETTLED)
    assert await ledger(session, row["id"], issue_id, "1510") == 0
