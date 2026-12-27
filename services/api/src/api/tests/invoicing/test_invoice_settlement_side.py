"""Port of src/lib/invoices/__tests__/invoice-settlement-side.test.ts (14 cases) and invoice-settlement-side.pg.test.ts
(3 cases). The SQL function invoice_settlement_side and its TypeScript twin are one Python rule here, so the pg parity
cases check the side read from the database against the rule's expected side, and the TS's second read through the twin
when the function fails has nothing to fall back to: a failed or empty read answers the 151x credit."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db_error import DatabaseError
from api.invoices import invoice_settlement_side as settlement
from api.invoices.invoice_settlement_side import (
  AR_CREDIT_SIDE,
  BANK_DEBIT_SIDE,
  InvoiceSettlementSide,
  invoice_settlement_side,
  invoice_settlement_side_for,
  resolve_invoice_settlement_side,
  settles_on_account,
  voucher_books_sale,
  voucher_reverses_sale,
  vouchers_booking_sale,
)
from api.tests.fixtures.kontantmetod_carry import CashCompany, carry_customer_invoice, insert_customer_invoice, seed_cash_company
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Row = tuple[str | None, Any, Any]


def lines(*rows: Row) -> list[dict[str, Any]]:
  return [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in rows]


@pytest.mark.parametrize(
  ("method", "journal_entry_id", "expected"),
  [
    ("cash", None, BANK_DEBIT_SIDE),
    # A kontantmetod invoice carried over the year end, or booked at issue before a method switch: its receivable sits on
    # 1510 (#3440).
    ("cash", "je-carry", AR_CREDIT_SIDE),
    ("accrual", None, AR_CREDIT_SIDE),
    ("accrual", "je-reg", AR_CREDIT_SIDE),
    # No settings row: faktureringsmetoden, as the SQL COALESCE.
    (None, None, AR_CREDIT_SIDE),
  ],
)
def test_the_side_by_method_and_booking(method: str | None, journal_entry_id: str | None, expected: InvoiceSettlementSide) -> None:
  assert invoice_settlement_side_for(method, journal_entry_id) == expected


@pytest.mark.parametrize(
  ("side", "account", "expected"),
  [
    # Unbooked kontantmetod invoice: where the money landed, the firm's liquid funds or the owner's private funds
    # (crm#1580).
    (BANK_DEBIT_SIDE, "1930", True),
    (BANK_DEBIT_SIDE, "1910", True),
    (BANK_DEBIT_SIDE, "2013", True),
    (BANK_DEBIT_SIDE, "2018", False),
    (BANK_DEBIT_SIDE, "1510", False),
    (BANK_DEBIT_SIDE, "2440", False),
    (BANK_DEBIT_SIDE, None, False),
    # Booked invoice: the receivable only.
    (AR_CREDIT_SIDE, "1510", True),
    (AR_CREDIT_SIDE, "1513", True),
    (AR_CREDIT_SIDE, "2013", False),
    (AR_CREDIT_SIDE, "1930", False),
  ],
)
def test_settles_on_account(side: InvoiceSettlementSide, account: str | None, expected: bool) -> None:
  assert settles_on_account(side, account) is expected


class TestVoucherBooksSale:
  @pytest.mark.parametrize(
    ("rows", "line_accounts", "expected"),
    [
      pytest.param([("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)], [], True, id="the sale booked at payment"),
      pytest.param([("2013", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)], [], True, id="the sale the customer paid the owner privately"),
      pytest.param([("1930", 1250, 0), ("1510", 0, 1250)], [], True, id="a receivable booked elsewhere (a migrated carry)"),
      pytest.param([("1930", 1000, 0), ("3740", 0.4, 0), ("1680", 0, 1000.4)], ["1680"], True, id="an outlay the invoice line posts to 1680"),
      pytest.param([("1930", 1000, 0), ("3740", 0.4, 0), ("1680", 0, 1000.4)], [], False, id="the same outlay when no line posts to 1680"),
      pytest.param([("1930", 500, 0), ("8313", 0, 500)], ["8313"], True, id="interest on an invoice line's 8xxx account"),
      pytest.param([("2013", 1250, 0), ("1930", 0, 1250)], [], False, id="a private withdrawal"),
      pytest.param([("1930", 1250, 0), ("2018", 0, 1250)], [], False, id="an owner deposit"),
      pytest.param([("2013", 1750, 0), ("3001", 0, 1000), ("2611", 0, 250), ("1930", 0, 500)], [], False, id="a sale next to a withdrawal from the bank"),
      pytest.param([("1930", 100, 0), ("3740", 0, 0), ("2018", 0, 100)], [], False, id="a 3xxx debit only (no sale credited)"),
      # The shapes tests/pg/invoice-voucher-books-sale-parity.pg.test.ts adds: the SQL twin it ran beside this rule is this function here.
      pytest.param([("2013", 2965, 0), ("7960", 14.5, 0), ("3308", 0, 2979.5)], [], True, id="a USD sale paid to the owner with a kursförlust"),
      pytest.param([("1930", 5000, 0), ("1513", 0, 5000)], [], True, id="a ROT claim cleared by Skatteverket"),
      pytest.param([("1930", 1000, 0), ("3740", 0.4, 0), ("1680", 0, 1000.4)], ["2420"], False, id="the outlay on 1680, a line on another account"),
      pytest.param([("1930", 3000, 0), ("2420", 0, 3000)], ["2420"], True, id="a deposit on the invoice line's 2420"),
      pytest.param([("1930", 500, 0), ("8313", 0, 500)], ["8313", "1385"], True, id="interest on one of two line accounts"),
      pytest.param([("1930", 1250, 0), ("2018", 0, 1250)], ["2010"], False, id="an owner deposit even when a line posts to 2010"),
      pytest.param([("2013", 1500, 0), ("1680", 0, 1000), ("1920", 0, 500)], ["1680"], False, id="a sale next to a withdrawal, on the line account"),
      pytest.param([("2013", 500, 0), ("1930", 750, 0), ("3001", 0, 1000), ("2611", 0, 250)], [], True, id="a 2013 debit next to a 19xx debit"),
      pytest.param([("1930", 100, 0), ("3001", 100, 0), ("2018", 0, 200)], [], False, id="a revenue debit only"),
      pytest.param([("1930", 100, 0), ("3001", 0, 0), ("2018", 0, 100)], [], False, id="a zero revenue credit"),
      pytest.param([("1930", "1250.00", "0.00"), ("3001", "0.00", "1250.00")], [], True, id="amounts as strings"),
      pytest.param([(None, 0, 100), ("1930", 100, 0)], [], False, id="a line without an account"),
      pytest.param([("1930", 100, 0), ("30011", 0, 100)], [], True, id="a five-digit 3-account (prefix, not arithmetic)"),
      pytest.param([], [], False, id="no lines at all"),
    ],
  )
  def test_shapes(self, rows: list[Row], line_accounts: list[str], expected: bool) -> None:
    assert voucher_books_sale(lines(*rows), line_accounts) is expected

  def test_reads_account_numbers_as_strings_by_prefix(self) -> None:
    assert voucher_books_sale(lines((None, 0, 100)), []) is False
    assert voucher_books_sale(lines(("1930", 0, "100")), []) is False
    assert voucher_books_sale(lines(("1519", 0, "100")), []) is True


# A kreditfaktura refunded under kontantmetoden.
@pytest.mark.parametrize(
  ("rows", "line_accounts", "expected"),
  [
    pytest.param([("1930", 0, 1250), ("3001", 1000, 0), ("2611", 250, 0)], [], True, id="the credit booked at refund"),
    pytest.param([("1930", 0, 500), ("3044", 500, 0)], [], True, id="a moms-free credit on 3044"),
    pytest.param([("1930", 0, 1000), ("1680", 1000, 0)], ["1680"], True, id="an outlay the original posts to 1680"),
    pytest.param([("1930", 0, 1000), ("1680", 1000, 0)], [], False, id="the same outlay when no line posts to 1680"),
    pytest.param([("1930", 0, 1250), ("1510", 1250, 0)], [], False, id="the refund of a credit booked on 1510 elsewhere"),
    pytest.param([("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)], [], False, id="a sale booked (the payment, not its refund)"),
    pytest.param([("1930", 0, 1250), ("2013", 1250, 0)], [], False, id="an owner withdrawal"),
    pytest.param([("1930", 0, 999), ("3001", 799.5, 0), ("2611", 199.75, 0), ("3740", 0, 0.25)], [], True, id="an öresavrundning credited beside the credit"),
    pytest.param([("1930", 0, 1), ("3740", 1, 0)], [], False, id="the öresavrundning alone"),
    pytest.param([("1930", 0, 1000), ("3740", 0.25, 0), ("6110", 999.75, 0)], [], False, id="a cost that debits the öresavrundning"),
    pytest.param([("1930", 0, 800), ("3001", 800, 0), ("2611", 200, 0), ("6570", 0, 200)], [], False, id="a sale taken back beside a credited cost"),
    pytest.param([("1930", 0, 1250), ("3001", 1000, 0), ("2641", 250, 0)], [], False, id="ingående moms on the debit side"),
    pytest.param([("3001", 100, 0), (None, 0, 100)], [], False, id="a line without an account"),
  ],
)
def test_voucher_reverses_sale(rows: list[Row], line_accounts: list[str], expected: bool) -> None:
  assert voucher_reverses_sale(lines(*rows), line_accounts) is expected


async def post_voucher(session: AsyncSession, company: CashCompany, number: int, debit: str, credit: str) -> str:
  entry = await insert_posted_journal_entry(
    session,
    company.seeded,
    voucher_number=number,
    lines=(Line(debit, debit_amount=1000, credit_amount=0), Line(credit, debit_amount=0, credit_amount=1000)),
  )
  return str(entry)


@pytest.mark.asyncio
class TestVouchersBookingSale:
  async def test_keeps_the_sales_and_reads_no_invoice_lines_when_all_book_one(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await seed_cash_company(session)
    invoice = await insert_customer_invoice(session, company)
    sale, carry = await post_voucher(session, company, 1, "1930", "3001"), await post_voucher(session, company, 2, "1930", "1510")

    async def unread(*_: Any) -> list[str]:
      raise AssertionError("the invoice's lines were read")

    monkeypatch.setattr(settlement, "invoice_line_posting_accounts", unread)
    assert await vouchers_booking_sale(session, invoice, [sale, carry]) == {sale, carry}

  async def test_reads_the_invoices_line_accounts_only_for_a_voucher_that_needs_them(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice = await insert_customer_invoice(session, company)
    for order, account in enumerate(("1680", None)):
      await session.execute(
        text("""
          INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, revenue_account)
          VALUES (:i, :o, 'Rad', 1, 'st', 500, 500, :a)
        """),
        {"i": invoice, "o": order, "a": account},
      )
    outlay, deposit = await post_voucher(session, company, 1, "1930", "1680"), await post_voucher(session, company, 2, "1930", "2018")
    assert await vouchers_booking_sale(session, invoice, [outlay, deposit]) == {outlay}

  async def test_reads_every_voucher_across_the_id_chunks(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    invoice = await insert_customer_invoice(session, company)
    ids = [await post_voucher(session, company, n + 1, "1930", "3001") for n in range(150)]
    assert await vouchers_booking_sale(session, invoice, ids) == set(ids)

  async def test_raises_when_the_lines_cannot_be_read(self, session: AsyncSession) -> None:
    with pytest.raises(DatabaseError):
      await vouchers_booking_sale(session, uuid4(), ["not-a-uuid"])


@pytest.mark.asyncio
class TestTheSideReadFromTheDatabase:
  @pytest.mark.parametrize(("method", "unbooked_side"), [("cash", BANK_DEBIT_SIDE), ("accrual", AR_CREDIT_SIDE)])
  async def test_unbooked_and_booked_invoice(self, session: AsyncSession, method: Any, unbooked_side: InvoiceSettlementSide) -> None:
    company = await seed_cash_company(session, method)
    unbooked = await insert_customer_invoice(session, company)
    assert await resolve_invoice_settlement_side(session, company.company_id, unbooked) == unbooked_side

    # Linked through invoices.journal_entry_id by a real carry (marker + link), the way the cut-off writes it.
    carried = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, carried)
    assert await resolve_invoice_settlement_side(session, company.company_id, carried) == AR_CREDIT_SIDE

  async def test_a_company_without_a_settings_row_is_on_faktureringsmetoden(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    company = CashCompany(seeded.user_id, seeded.company_id, seeded.fiscal_period_id, seeded.fiscal_period_id)
    assert await invoice_settlement_side(session, await insert_customer_invoice(session, company), seeded.company_id) == AR_CREDIT_SIDE

  async def test_answers_nothing_for_another_companys_invoice(self, session: AsyncSession) -> None:
    owner, other = await seed_cash_company(session), await seed_cash_company(session)
    invoice: UUID = await insert_customer_invoice(session, owner)
    assert await invoice_settlement_side(session, invoice, other.company_id) is None
    assert await resolve_invoice_settlement_side(session, other.company_id, invoice) == AR_CREDIT_SIDE

  async def test_answers_the_151x_credit_when_the_read_fails_and_leaves_the_session_usable(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session)
    assert await resolve_invoice_settlement_side(session, company.company_id, "not-a-uuid") == AR_CREDIT_SIDE
    invoice = await insert_customer_invoice(session, company)
    assert await resolve_invoice_settlement_side(session, company.company_id, invoice) == BANK_DEBIT_SIDE
