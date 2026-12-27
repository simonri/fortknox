"""Port of tests/pg/link-invoice-voucher-owner-paid.pg.test.ts (20261031225028, crm#1580; 20261109060100, #146).

An enskild firma on kontantmetoden whose customer paid the owner privately books the sale Dr 2013 / Cr 30xx (+ 26xx). That
verifikat is the sale's whole booking, as a Dr 1930 receipt is, so the link settles the invoice on it, and the periodisk
sammanställning finds the buyer. On that side the verifikat must also book the invoice's sale or its receivable: a private
withdrawal or an owner deposit is refused.

invoice_settlement_line() and its twin settlesOnAccount are one function here (settles_on_account), so the parity case
pins the SQL function's answers. All amounts are synthetic; only the shape is the report's."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.invoices.invoice_settlement_side import AR_CREDIT_SIDE, BANK_DEBIT_SIDE, InvoiceSettlementSide, settles_on_account
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.tests.fixtures.kontantmetod_carry import CashCompany, carry_customer_invoice, insert_customer_invoice, next_seq, seed_cash_company
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NO_AR_CREDIT = (False, "LINK_VOUCHER_NO_AR_CREDIT")
NO_SALE = (False, "LINK_VOUCHER_NO_SALE")

PAID_TO_OWNER = (Line("2013", debit_amount=2965), Line("7960", debit_amount="14.5"), Line("3308", credit_amount="2979.5"))
"""The reported shape: paid to the owner's wallet, with a kursförlust."""


async def link(session: AsyncSession, company: CashCompany, invoice_id: UUID, voucher_id: UUID, amount: int | None = None) -> dict[str, Any]:
  return await link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, company.user_id, company.company_id, None, amount)


def refusal(result: dict[str, Any]) -> tuple[bool, str | None]:
  return result["ok"], result.get("code")


def paid(result: dict[str, Any]) -> tuple[Any, ...]:
  assert result["ok"], result
  return result["invoice_status"], result["payment_amount"]


async def voucher(session: AsyncSession, company: CashCompany, *lines: Line) -> UUID:
  return await insert_posted_journal_entry(
    session,
    company.seeded,
    voucher_number=next_seq() % 1_000_000_000,
    entry_date=date(2026, 11, 20),
    description="Tjänst EU-kund, betald till ägarens plånbok",
    lines=lines,
  )


async def journal_count(session: AsyncSession, company: CashCompany) -> int:
  return await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=company.company_id)


async def insert_invoice_item(session: AsyncSession, invoice_id: UUID, amount: int, revenue_account: str | None) -> None:
  await session.execute(
    text("""
      INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount, revenue_account)
      VALUES (:i, 0, 'Utlägg', 1, 'st', :amount, :amount, 0, 0, :account)
    """),
    {"i": invoice_id, "amount": amount, "account": revenue_account},
  )


async def payment_vouchers(session: AsyncSession, invoice_id: UUID) -> list[UUID]:
  return list((await session.execute(text("SELECT journal_entry_id FROM invoice_payments WHERE invoice_id = :i"), {"i": invoice_id})).scalars())


@pytest.mark.asyncio
class TestAKontantmetodSaleTheCustomerPaidToTheOwner:
  async def test_links_the_reported_usd_sale_to_its_invoice_and_books_nothing(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    invoice_id = await insert_customer_invoice(
      session, company, subtotal=300, vat=0, currency="USD", exchange_rate=Decimal("9.9317"), total_sek=Decimal("2979.5")
    )
    voucher_id = await voucher(session, company, *PAID_TO_OWNER)
    before = await journal_count(session, company)

    result = await link(session, company, invoice_id, voucher_id)

    assert paid(result) == ("paid", 300)
    assert result["fx_journal_entry_id"] is None
    assert await journal_count(session, company) == before
    # The link the periodisk sammanställning follows to the buyer (invoice_payments.journal_entry_id).
    assert await payment_vouchers(session, invoice_id) == [voucher_id]

  async def test_settles_a_sek_invoice_on_the_2013_debit(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    invoice_id = await insert_customer_invoice(session, company, subtotal=1000, vat=250)
    voucher_id = await voucher(session, company, Line("2013", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250))

    assert paid(await link(session, company, invoice_id, voucher_id)) == ("paid", 1250)

  async def test_still_refuses_a_debit_that_is_neither_liquid_funds_nor_the_owners(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    invoice_id = await insert_customer_invoice(session, company, subtotal=1000, vat=250)
    voucher_id = await voucher(session, company, Line("2018", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250))

    assert refusal(await link(session, company, invoice_id, voucher_id)) == NO_AR_CREDIT
    assert await payment_vouchers(session, invoice_id) == []

  async def test_refuses_a_private_withdrawal_as_if_it_were_a_sale(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    invoice_id = await insert_customer_invoice(session, company, subtotal=1000, vat=250)
    voucher_id = await voucher(session, company, Line("2013", debit_amount=1250), Line("1930", credit_amount=1250))
    before = await journal_count(session, company)

    assert refusal(await link(session, company, invoice_id, voucher_id)) == NO_SALE
    assert await payment_vouchers(session, invoice_id) == []
    state = (await session.execute(text("SELECT status, paid_amount FROM invoices WHERE id = :i"), {"i": invoice_id})).one()
    assert tuple(state) == ("sent", 0)
    assert await journal_count(session, company) == before

  async def test_refuses_an_owner_deposit_as_if_it_were_a_sale(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    invoice_id = await insert_customer_invoice(session, company, subtotal=1000, vat=250)
    voucher_id = await voucher(session, company, Line("1930", debit_amount=1250), Line("2018", credit_amount=1250))

    assert refusal(await link(session, company, invoice_id, voucher_id)) == NO_SALE
    assert await payment_vouchers(session, invoice_id) == []

  async def test_refuses_a_sale_next_to_a_withdrawal_from_the_bank_the_2013_debit_would_over_count(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    invoice_id = await insert_customer_invoice(session, company, subtotal=1000, vat=250)
    voucher_id = await voucher(
      session,
      company,
      Line("2013", debit_amount=1750),
      Line("3001", credit_amount=1000),
      Line("2611", credit_amount=250),
      Line("1930", credit_amount=500),
    )

    assert refusal(await link(session, company, invoice_id, voucher_id, 1250)) == NO_SALE
    assert await payment_vouchers(session, invoice_id) == []

  async def test_links_a_receivable_booked_outside_the_invoice_on_the_bank_debit_side(self, session: AsyncSession) -> None:
    # A migrated year-end carry or a manual Dr 1510 verifikat: the invoice has no journal_entry_id, so it reads the 19xx
    # debit, and the payment clears the receivable instead of booking revenue.
    company = await seed_cash_company(session, "cash")
    invoice_id = await insert_customer_invoice(session, company, subtotal=1000, vat=250)
    voucher_id = await voucher(session, company, Line("1930", debit_amount=1250), Line("1510", credit_amount=1250))

    assert paid(await link(session, company, invoice_id, voucher_id)) == ("paid", 1250)

  async def test_links_an_outlay_credited_to_the_account_the_invoice_line_posts_to_and_only_then(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    outlay_invoice = await insert_customer_invoice(session, company, subtotal=1000, vat=0)
    await insert_invoice_item(session, outlay_invoice, 1000, "1680")
    other_invoice = await insert_customer_invoice(session, company, subtotal=1000, vat=0)
    await insert_invoice_item(session, other_invoice, 1000, None)
    outlay = (Line("1930", debit_amount=1000), Line("3740", debit_amount="0.4"), Line("1680", credit_amount="1000.4"))

    assert refusal(await link(session, company, other_invoice, await voucher(session, company, *outlay))) == NO_SALE
    assert paid(await link(session, company, outlay_invoice, await voucher(session, company, *outlay))) == ("paid", 1000)

  async def test_answers_a_voucher_with_no_settlement_line_as_before_not_as_a_missing_sale(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    invoice_id = await insert_customer_invoice(session, company, subtotal=1000, vat=250)
    voucher_id = await voucher(session, company, Line("6110", debit_amount=1250), Line("2440", credit_amount=1250))

    assert refusal(await link(session, company, invoice_id, voucher_id)) == NO_AR_CREDIT

  async def test_keeps_a_booked_carried_kontantmetod_invoice_on_its_151x_credit(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    invoice_id = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, invoice_id)
    voucher_id = await voucher(session, company, Line("2013", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250))

    assert refusal(await link(session, company, invoice_id, voucher_id)) == NO_AR_CREDIT


ACCOUNTS = ("1910", "1930", "1940", "1510", "1513", "2013", "2018", "2010", "2440", "3308", "20130")


@pytest.mark.parametrize(
  ("side", "settling"),
  [
    pytest.param(BANK_DEBIT_SIDE, {"1910", "1930", "1940", "2013"}, id="bank_debit"),
    pytest.param(AR_CREDIT_SIDE, {"1510", "1513"}, id="ar_credit"),
  ],
)
def test_the_accounts_that_settle_on_a_side(side: InvoiceSettlementSide, settling: set[str]) -> None:
  assert {account for account in ACCOUNTS if settles_on_account(side, account)} == settling
