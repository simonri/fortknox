"""Port of tests/pg/accrued-income-on-invoices.pg.test.ts: upplupna intäkter (17xx) on customer invoice lines (#62).

- the widened CHECKs: invoice_items and a revenue schedule take a 17xx interim account, and still refuse anything
  outside 17xx/29xx;
- the booking through the real doors: an October invoice for August and September consulting
  (create_invoice_journal_entry, then create_schedules_for_customer_invoice as the issue and Bokför doors run them) books
  Dr 1510 / Cr 1790 (net) + Cr 2611 on the invoice date, and each month Dr 1790 / Cr 3001 on its own last day, so 1790
  nets to zero and every verifikat balances;
- a month behind the company lock date refuses the booking before any voucher number is drawn.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.accruals_from_invoices import ScheduleCreationResult, create_schedules_for_customer_invoice
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.invoice_entries import create_invoice_journal_entry
from api.bookkeeping.service import AccruedIncomePeriodLockedError
from api.invoices.rows import select_invoice_with_customer_and_items
from api.tests.fixtures.pg import Seeded, commit_checks, refused, scalar, seed_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice, insert_items, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

USER = CommitActor(type="user")


async def seed_company_with_2026(session: AsyncSession, **settings: Any) -> Seeded:
  s = await seed_company(session)
  await upsert_settings(session, s.company_id, s.user_id, entity_type="aktiebolag", accounting_method="accrual", vat_registered=True, **settings)
  return s


async def october_invoice(session: AsyncSession, s: Seeded, balance_account: str) -> dict[str, Any]:
  """A sent October invoice: one 20 000 kr line for August and September consulting on `balance_account`, 25 % moms, read
  as the issue doors read it."""
  customer = await insert_customer(session, s.company_id, s.user_id, "Kund AB", customer_type="swedish_business")
  invoice_id = await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status="sent",
    invoice_number="F-1",
    customer_id=customer,
    invoice_date=date(2026, 10, 15),
    due_date=date(2026, 11, 14),
    subtotal=Decimal(20000),
    vat_amount=Decimal(5000),
    total=Decimal(25000),
    document_type="invoice",
    paid_amount=Decimal(0),
    remaining_amount=Decimal(25000),
  )
  line = {
    "description": "Konsultation augusti-september",
    "quantity": 1,
    "unit": "st",
    "unit_price": 20000,
    "line_total": 20000,
    "vat_rate": 25,
    "vat_amount": 5000,
    "accrual_period_start": date(2026, 8, 1),
    "accrual_period_end": date(2026, 9, 30),
    "accrual_balance_account": balance_account,
  }
  await insert_items(session, invoice_id, [line])
  invoice = await select_invoice_with_customer_and_items(session, str(invoice_id))
  assert invoice is not None
  return invoice


async def book(session: AsyncSession, s: Seeded, invoice: dict[str, Any]) -> dict[str, Any] | None:
  return await run_with_actor(USER, lambda: create_invoice_journal_entry(session, s.company_id, s.user_id, invoice, "aktiebolag", "Kund AB"))


async def posted_lines(session: AsyncSession, company_id: UUID) -> list[tuple[str, str, Decimal, Decimal]]:
  rows = await session.execute(
    text("""
      SELECT je.entry_date::text, l.account_number, l.debit_amount, l.credit_amount
        FROM journal_entries je JOIN journal_entry_lines l ON l.journal_entry_id = je.id
       WHERE je.company_id = :c AND je.status = 'posted' ORDER BY je.entry_date, je.voucher_number, l.account_number
    """),
    {"c": company_id},
  )
  return [(day, account, debit, credit) for day, account, debit, credit in rows]


class TestTheWidenedChecks:
  async def test_accepts_a_17xx_interim_account_on_an_invoice_line_and_a_revenue_schedule_and_still_refuses_nonsense(self, session: AsyncSession) -> None:
    s = await seed_company_with_2026(session)
    invoice = await october_invoice(session, s, "1790")
    assert invoice["items"][0]["accrual_balance_account"] == "1790"

    async def insert_item(account: str) -> None:
      await session.execute(
        text("""
          INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount,
                                     accrual_period_start, accrual_period_end, accrual_balance_account)
          VALUES (:i, 1, 'Rad', 1, 'st', 100, 100, 25, 25, '2026-08-01', '2026-08-31', :account)
        """),
        {"i": invoice["id"], "account": account},
      )

    for account in ("1750", "2970"):
      await insert_item(account)
    for account in ("1510", "3001", "179"):
      async with refused(session, "invoice_items_accrual_account_range"):
        await insert_item(account)

    async def insert_schedule(account: str) -> None:
      await session.execute(
        text("""
          INSERT INTO accrual_schedules (user_id, company_id, direction, invoice_id, balance_account, target_account, total_amount,
                                         period_start, period_end, months, posting_floor_date)
          VALUES (:u, :c, 'revenue', :i, :account, '3001', 20000, '2026-08-01', '2026-09-30', 2, '2026-10-15')
        """),
        {"u": s.user_id, "c": s.company_id, "i": invoice["id"], "account": account},
      )

    for account in ("1790", "2970"):
      await insert_schedule(account)
    for account in ("1930", "3001"):
      async with refused(session, "accrual_schedules_balance_account_range"):
        await insert_schedule(account)


class TestBookingAnOctoberInvoiceForAugustAndSeptember:
  async def test_credits_1790_on_the_invoice_date_and_books_each_month_dr_1790_cr_3001_on_its_last_day(self, session: AsyncSession) -> None:
    s = await seed_company_with_2026(session)
    invoice = await october_invoice(session, s, "1790")
    entry = await book(session, s, invoice)
    assert entry is not None
    schedules = await run_with_actor(
      USER, lambda: create_schedules_for_customer_invoice(session, s.company_id, s.user_id, invoice, invoice["items"], entry["id"], "aktiebolag")
    )
    assert schedules == ScheduleCreationResult(created=1, failed=0, releases_failed=0)

    lines = await posted_lines(session, s.company_id)
    assert lines == [
      ("2026-08-31", "1790", 10000, 0),
      ("2026-08-31", "3001", 0, 10000),
      ("2026-09-30", "1790", 10000, 0),
      ("2026-09-30", "3001", 0, 10000),
      # The invoice: no revenue on 3001 in October, moms on the invoice date.
      ("2026-10-15", "1510", 25000, 0),
      ("2026-10-15", "1790", 0, 20000),
      ("2026-10-15", "2611", 0, 5000),
    ]
    # 1790 nets to zero once the invoice is booked, and every verifikat balances.
    assert sum(debit - credit for _, account, debit, credit in lines if account == "1790") == 0
    await commit_checks(session)

    installments = await session.execute(
      text("""
        SELECT i.period_month::text, i.status FROM accrual_schedule_installments i JOIN accrual_schedules s ON s.id = i.schedule_id
         WHERE s.company_id = :c ORDER BY i.period_month
      """),
      {"c": s.company_id},
    )
    assert [tuple(row) for row in installments] == [("2026-08-01", "posted"), ("2026-09-01", "posted")]
    schedule = await session.execute(
      text("SELECT direction, balance_account, target_account, status FROM accrual_schedules WHERE company_id = :c"), {"c": s.company_id}
    )
    assert [tuple(row) for row in schedule] == [("revenue", "1790", "3001", "completed")]

  async def test_refuses_the_booking_drawing_no_voucher_number_when_a_month_lies_behind_the_company_lock_date(self, session: AsyncSession) -> None:
    s = await seed_company_with_2026(session, bookkeeping_locked_through=date(2026, 8, 31))
    invoice = await october_invoice(session, s, "1790")
    with pytest.raises(AccruedIncomePeriodLockedError) as refusal:
      await book(session, s, invoice)
    assert refusal.value.code == "INVOICE_ACCRUED_INCOME_PERIOD_LOCKED"
    assert refusal.value.blocked == [{"date": "2026-08-31", "reason": "company_lock_date_covers"}]
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id) == 0
