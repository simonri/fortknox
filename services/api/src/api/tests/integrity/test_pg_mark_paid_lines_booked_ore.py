"""Port of tests/pg/mark-paid-lines-booked-ore.pg.test.ts: "Markera som betald" with the person's own rows, for a SEK
customer invoice whose own verifikat booked the öresavrundning (1510 at the rounded "Att betala", the öre on 3740).

Rows that clear what 1510 carries settle the invoice in full, whatever reached the bank; rows that would close it with
öre left on 1510 are refused (INVOICE_PAID_ORE_LEFT) with nothing written. Part payments and invoices whose 1510
carries the total are planned as before. The judge is the ledger itself: 1510 over the invoice's verifikat, summed from
journal_entry_lines, against the kundreskontra.

The door is api.invoices.settle_invoice_payment.settle_invoice_payment, ported at the previous pin: the ore-left plan
arrives with invoicing.delta.17 (src/lib/invoices/settle-invoice-payment.ts), so the five cases that need it are
behind_pin on that row until it closes; the two "as before" cases run. The TS door also passed paymentSource 'manual',
which the previous pin's port does not take yet; it only sets invoice_payments.source and the link basis, which no case
reads, so the calls leave it out.
"""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.rows import pg_row
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.tests.fixtures.bank_row_shapes import Books, books
from api.tests.fixtures.pg import Line, insert_posted_journal_entry
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ore_left = behind_pin("files", "src/lib/invoices/settle-invoice-payment.ts", "settleInvoicePayment's ore-left plan (INVOICE_PAID_ORE_LEFT)")

type Row = tuple[str, Decimal | int, Decimal | int]

PAID_ON = "2026-03-20"
D = Decimal


async def invoice(session: AsyncSession, b: Books, total: Decimal, lines: list[Row]) -> tuple[dict[str, Any], UUID]:
  issue_id = await insert_posted_journal_entry(
    session,
    b.seeded,
    voucher_number=0,
    entry_date=date(2026, 3, 1),
    description="Kundfaktura",
    source_type="invoice_created",
    lines=[Line(a, debit_amount=d, credit_amount=c) for a, d, c in lines],
  )
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": b.user_id, "c": b.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency,
         subtotal, vat_amount, total, vat_treatment, vat_rate, status, paid_amount, remaining_amount, journal_entry_id)
      VALUES (:id, :u, :c, :customer, :number, '2026-03-01', '2026-03-31', 'SEK',
              :total, 0, :total, 'standard_25', 25, 'sent', 0, :total, :issue)
    """),
    {"id": invoice_id, "u": b.user_id, "c": b.company_id, "customer": customer_id, "number": f"F-{str(invoice_id)[:8]}", "total": total, "issue": issue_id},
  )
  stored = (await session.execute(text("SELECT * FROM invoices WHERE id = :id"), {"id": invoice_id})).mappings().one()
  return {**pg_row(stored), "customer": {"name": "Kund AB"}}, issue_id


async def rounded_up(session: AsyncSession, b: Books) -> tuple[dict[str, Any], UUID]:
  """999,75 issued with 1510 at 1 000 and the 0,25 credited to 3740."""
  return await invoice(session, b, D("999.75"), [("1510", 1000, 0), ("3001", 0, D("799.8")), ("2611", 0, D("199.95")), ("3740", 0, D("0.25"))])


async def rounded_down(session: AsyncSession, b: Books) -> tuple[dict[str, Any], UUID]:
  """1 000,40 issued with 1510 at 1 000 and the 0,40 debited to 3740."""
  return await invoice(session, b, D("1000.4"), [("1510", 1000, 0), ("3740", D("0.4"), 0), ("3001", 0, D("800.32")), ("2611", 0, D("200.08"))])


async def exact(session: AsyncSession, b: Books) -> tuple[dict[str, Any], UUID]:
  """999,75 issued with 1510 at the total: the öre are the payment's to book."""
  return await invoice(session, b, D("999.75"), [("1510", D("999.75"), 0), ("3001", 0, D("799.8")), ("2611", 0, D("199.95"))])


async def settle(session: AsyncSession, b: Books, row: Mapping[str, Any], lines: list[Row]) -> dict[str, Any]:
  custom_lines = [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in lines]

  async def run() -> dict[str, Any]:
    return await settle_invoice_payment(
      session,
      b.company_id,
      b.user_id,
      invoice=row,
      # The doors pay the customer settlement the rows debit.
      payment_amount_in_invoice_currency=sum((D(line["debit_amount"]) for line in custom_lines), D(0)),
      payment_date=PAID_ON,
      accounting_method="accrual",
      entity_type="aktiebolag",
      custom_lines=custom_lines,
      settlement_account_number="1930",
    )

  return await run_with_actor(CommitActor("user"), run)


def matches(actual: Any, expected: Any) -> bool:
  """toMatchObject: every expected key present and equal, numbers compared as decimals."""
  if isinstance(expected, Mapping):
    return isinstance(actual, Mapping) and all(k in actual and matches(actual[k], v) for k, v in expected.items())
  if isinstance(expected, (int, float, Decimal)) and not isinstance(expected, bool):
    return isinstance(actual, (int, float, Decimal)) and not isinstance(actual, bool) and D(str(actual)) == D(str(expected))
  return actual == expected


async def reload(session: AsyncSession, row: Mapping[str, Any]) -> dict[str, Any]:
  """The invoice as a door reads it again after a payment."""
  stored = (
    await session.execute(text("SELECT paid_amount, remaining_amount, status FROM invoices WHERE id = :id"), {"id": UUID(str(row["id"]))})
  ).one()
  return {**row, "status": stored.status, "paid_amount": stored.paid_amount, "remaining_amount": stored.remaining_amount}


async def invoice_row(session: AsyncSession, invoice_id: Any) -> dict[str, Any]:
  stored = (
    await session.execute(text("SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = :id"), {"id": UUID(str(invoice_id))})
  ).one()
  return {"status": stored.status, "paid": stored.paid_amount, "remaining": stored.remaining_amount}


async def ledger(session: AsyncSession, invoice_id: Any, issue_id: UUID, account: str) -> Decimal:
  """Debit less credit on `account` over the issue verifikat and every payment verifikat of the invoice."""
  return (
    await session.execute(
      text("""
        SELECT COALESCE(SUM(l.debit_amount - l.credit_amount), 0)
          FROM journal_entry_lines l
         WHERE l.account_number = :account
           AND (l.journal_entry_id = :issue
                OR l.journal_entry_id IN (SELECT journal_entry_id FROM invoice_payments WHERE invoice_id = :invoice))
      """),
      {"invoice": UUID(str(invoice_id)), "issue": issue_id, "account": account},
    )
  ).scalar_one()


async def written(session: AsyncSession, b: Books, invoice_id: Any) -> dict[str, int]:
  row = (
    await session.execute(
      text("""
        SELECT (SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_id = :i) AS vouchers,
               (SELECT count(*) FROM invoice_payments WHERE invoice_id = :i) AS payment_rows
      """),
      {"c": b.company_id, "i": UUID(str(invoice_id))},
    )
  ).one()
  return {"vouchers": row.vouchers, "paymentRows": row.payment_rows}


class TestMarkPaidWithOwnRowsTheInvoiceVerifikatHavingBookedTheOre:
  @ore_left
  async def test_rounded_up_rows_at_the_reskontra_figure_are_refused_with_nothing_written(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await rounded_up(session, b)

    outcome = await settle(session, b, row, [("1930", D("999.75"), 0), ("1510", 0, D("999.75"))])

    assert matches(outcome, {"ok": False, "code": "INVOICE_PAID_ORE_LEFT", "details": {"carried": 1000, "cleared": D("999.75"), "left": D("0.25")}})
    assert await written(session, b, row["id"]) == {"vouchers": 0, "paymentRows": 0}
    assert await invoice_row(session, row["id"]) == {"status": "sent", "paid": 0, "remaining": D("999.75")}
    assert await ledger(session, row["id"], issue_id, "1510") == 1000

  @ore_left
  async def test_rounded_up_rows_that_clear_the_1000_settle_in_full(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await rounded_up(session, b)

    outcome = await settle(session, b, row, [("1930", 1000, 0), ("1510", 0, 1000)])

    assert matches(outcome, {"ok": True, "newStatus": "paid", "newRemaining": 0})
    assert await invoice_row(session, row["id"]) == {"status": "paid", "paid": D("999.75"), "remaining": 0}
    assert await ledger(session, row["id"], issue_id, "1510") == 0
    # The öresavrundning stays where the issue verifikat put it, once.
    assert await ledger(session, row["id"], issue_id, "3740") == D("-0.25")

  @ore_left
  async def test_rounded_up_the_exact_total_paid_1510_gives_up_1000_and_3740_takes_the_ore_back(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await rounded_up(session, b)

    outcome = await settle(session, b, row, [("1930", D("999.75"), 0), ("3740", D("0.25"), 0), ("1510", 0, 1000)])

    assert matches(outcome, {"ok": True, "newStatus": "paid", "newRemaining": 0})
    assert await invoice_row(session, row["id"]) == {"status": "paid", "paid": D("999.75"), "remaining": 0}
    assert await ledger(session, row["id"], issue_id, "1510") == 0
    assert await ledger(session, row["id"], issue_id, "3740") == 0
    assert await ledger(session, row["id"], issue_id, "1930") == D("999.75")

  @ore_left
  async def test_rounded_up_paid_in_two_the_last_payment_closes_1510_the_reskontra_figure_is_refused(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await rounded_up(session, b)
    first = await settle(session, b, row, [("1930", 500, 0), ("1510", 0, 500)])
    assert matches(first, {"ok": True, "newStatus": "partially_paid", "newRemaining": D("499.75")})
    rest = await reload(session, row)

    refused = await settle(session, b, rest, [("1930", D("499.75"), 0), ("1510", 0, D("499.75"))])
    assert matches(refused, {"ok": False, "code": "INVOICE_PAID_ORE_LEFT", "details": {"carried": 500, "cleared": D("499.75"), "left": D("0.25")}})
    assert await written(session, b, row["id"]) == {"vouchers": 1, "paymentRows": 1}

    settled = await settle(session, b, rest, [("1930", D("499.75"), 0), ("1510", 0, 500), ("3740", D("0.25"), 0)])
    assert matches(settled, {"ok": True, "newStatus": "paid", "newRemaining": 0})
    assert await invoice_row(session, row["id"]) == {"status": "paid", "paid": D("999.75"), "remaining": 0}
    assert await ledger(session, row["id"], issue_id, "1510") == 0
    assert await ledger(session, row["id"], issue_id, "3740") == 0

  @ore_left
  async def test_rounded_down_rows_that_credit_1510_the_ore_total_are_refused_rows_that_clear_the_1000_settle_it(
    self, session: AsyncSession
  ) -> None:
    b = await books(session)
    row, issue_id = await rounded_down(session, b)

    refused = await settle(session, b, row, [("1930", D("1000.4"), 0), ("1510", 0, D("1000.4"))])
    assert matches(refused, {"ok": False, "code": "INVOICE_PAID_ORE_LEFT", "details": {"carried": 1000, "cleared": D("1000.4"), "left": D("-0.4")}})
    assert await written(session, b, row["id"]) == {"vouchers": 0, "paymentRows": 0}

    settled = await settle(session, b, row, [("1930", 1000, 0), ("1510", 0, 1000)])
    assert matches(settled, {"ok": True, "newStatus": "paid", "newRemaining": 0})
    assert await invoice_row(session, row["id"]) == {"status": "paid", "paid": D("1000.4"), "remaining": 0}
    assert await ledger(session, row["id"], issue_id, "1510") == 0
    assert await ledger(session, row["id"], issue_id, "3740") == D("0.4")

  async def test_a_part_payment_is_planned_as_before(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await rounded_up(session, b)

    outcome = await settle(session, b, row, [("1930", 500, 0), ("1510", 0, 500)])

    assert matches(outcome, {"ok": True, "newStatus": "partially_paid", "newRemaining": D("499.75")})
    assert await ledger(session, row["id"], issue_id, "1510") == 500

  async def test_an_invoice_whose_1510_carries_its_total_settles_on_the_same_rows_as_before(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await exact(session, b)

    outcome = await settle(session, b, row, [("1930", D("999.75"), 0), ("1510", 0, D("999.75"))])

    assert matches(outcome, {"ok": True, "newStatus": "paid", "newRemaining": 0})
    assert await ledger(session, row["id"], issue_id, "1510") == 0
