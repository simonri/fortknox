"""Port of tests/pg/link-invoice-voucher-carried.pg.test.ts (20261018131110, #3440): under kontantmetoden an invoice
carried over the year end is settled on its 1510 credit, like faktureringsmetoden, while an unbooked one keeps the 19xx
debit. api.invoices.invoice_settlement_side is the one rule; link_invoice_to_voucher_rpc reads it.

The anon EXECUTE grant is dropped (PLAN 4.1 step 4: no database roles), and RLS hiding another company's invoice is the
company_id the port reads it by."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.invoices.invoice_settlement_side import invoice_settlement_side
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.tests.fixtures.kontantmetod_carry import CashCompany, carry_customer_invoice, insert_customer_invoice, next_seq, seed_cash_company
from api.tests.fixtures.pg import Line, as_user, insert_posted_journal_entry, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CASH_RECEIPT = (Line("1930", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250))
CLEARING = (Line("1930", debit_amount=1250), Line("1510", credit_amount=1250))


async def link(session: AsyncSession, company: CashCompany, invoice_id: UUID, voucher_id: UUID) -> dict[str, Any]:
  return await link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, company.user_id, company.company_id, None)


async def side(session: AsyncSession, company_id: UUID, invoice_id: UUID) -> tuple[str, str, str] | None:
  found = await invoice_settlement_side(session, invoice_id, company_id)
  return None if found is None else (found.side, found.account_prefix, found.entry_side)


async def voucher(session: AsyncSession, company: CashCompany, lines: tuple[Line, ...], entry_date: date = date(2027, 1, 20)) -> UUID:
  return await insert_posted_journal_entry(
    session,
    company.seeded,
    fiscal_period_id=company.next_period_id if entry_date > date(2026, 12, 31) else company.fiscal_period_id,
    voucher_number=next_seq() % 1_000_000_000,
    entry_date=entry_date,
    description="Inbetalning",
    lines=lines,
  )


async def journal_count(session: AsyncSession, company: CashCompany) -> int:
  return await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=company.company_id)


class TestInvoiceSettlementSide:
  async def test_names_the_19xx_debit_only_for_an_unbooked_kontantmetod_invoice(self, session: AsyncSession) -> None:
    cash = await seed_cash_company(session, "cash")
    unbooked = await insert_customer_invoice(session, cash)
    carried = await insert_customer_invoice(session, cash)
    await carry_customer_invoice(session, cash, carried)
    accrual = await seed_cash_company(session, "accrual")
    accrual_invoice = await insert_customer_invoice(session, accrual)

    assert await side(session, cash.company_id, unbooked) == ("bank_debit", "19", "debit")
    assert await side(session, cash.company_id, carried) == ("ar_credit", "151", "credit")
    assert await side(session, accrual.company_id, accrual_invoice) == ("ar_credit", "151", "credit")

  async def test_answers_a_member_for_its_own_company_only(self, session: AsyncSession) -> None:
    mine, theirs = await seed_cash_company(session), await seed_cash_company(session)
    my_invoice = await insert_customer_invoice(session, mine)
    their_invoice = await insert_customer_invoice(session, theirs)

    async with as_user(session, mine.user_id, mine.company_id):
      assert await side(session, mine.company_id, my_invoice) is not None
      assert await side(session, mine.company_id, their_invoice) is None


class TestLinkOnACarriedKontantmetodInvoice:
  async def test_refuses_a_revenue_and_moms_cash_verifikat_it_would_declare_the_moms_again(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)

    result = await link(session, company, invoice_id, await voucher(session, company, CASH_RECEIPT))

    assert (result["ok"], result["code"]) == (False, "LINK_VOUCHER_NO_AR_CREDIT")
    assert await scalar(session, "SELECT count(*) FROM invoice_payments WHERE invoice_id = :i", i=invoice_id) == 0

  async def test_settles_on_a_dr_1930_cr_1510_clearing_and_writes_nothing_in_the_journal(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)
    voucher_id = await voucher(session, company, CLEARING)
    before = await journal_count(session, company)

    result = await link(session, company, invoice_id, voucher_id)

    assert (result["ok"], result.get("invoice_status")) == (True, "paid")
    assert result["payment_amount"] == 1250
    assert result["fx_journal_entry_id"] is None
    assert await journal_count(session, company) == before
    payments = (await session.execute(text("SELECT payment_date, amount FROM invoice_payments WHERE invoice_id = :i"), {"i": invoice_id})).all()
    assert [tuple(row) for row in payments] == [(date(2027, 1, 20), 1250)]

  async def test_books_the_fx_residual_for_a_foreign_carried_invoice_settled_in_plain_sek(self, session: AsyncSession) -> None:
    # EUR 125 at 11.00: the carry booked 1510 at 1 375 kr. The customer pays 1 400 kr, booked plain SEK: a 25 kr
    # kursvinst, Dr 1510 / Cr 3960.
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company, subtotal=100, vat=25, currency="EUR", exchange_rate=Decimal(11), total_sek=Decimal(1375))
    await carry_customer_invoice(
      session, company, invoice_id, (Line("1510", debit_amount=1375), Line("3001", credit_amount=1100), Line("2611", credit_amount=275))
    )
    voucher_id = await voucher(session, company, (Line("1930", debit_amount=1400), Line("1510", credit_amount=1400)))

    result = await link(session, company, invoice_id, voucher_id)

    assert (result["ok"], result.get("invoice_status")) == (True, "paid")
    assert (result["payment_amount"], result["fx_settled_sek"], result["fx_residual_sek"]) == (125, 1400, -25)
    lines = await session.execute(
      text("""
        SELECT l.account_number, l.debit_amount, l.credit_amount
          FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
         WHERE e.id = CAST(:e AS uuid) AND e.status = 'posted' AND e.entry_date = '2027-01-20'
         ORDER BY l.sort_order
      """),
      {"e": str(result["fx_journal_entry_id"])},
    )
    assert [tuple(row) for row in lines] == [("1510", 25, 0), ("3960", 0, 25)]

  async def test_still_settles_an_unlinked_kontantmetod_invoice_on_the_19xx_debit(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice_id = await insert_customer_invoice(session, company)

    result = await link(session, company, invoice_id, await voucher(session, company, CASH_RECEIPT, date(2026, 12, 10)))

    assert (result["ok"], result.get("invoice_status")) == (True, "paid")
    assert result["payment_amount"] == 1250
    # ... and a verifikat with no 19xx debit is still not its payment.
    other = await insert_customer_invoice(session, company)
    no_bank = await voucher(session, company, (Line("1510", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250)))
    refused = await link(session, company, other, no_bank)
    assert (refused["ok"], refused["code"]) == (False, "LINK_VOUCHER_NO_AR_CREDIT")
