"""Port of src/lib/webshop-orders/__tests__/order-bank-row.test.ts (16): the bank row a webshop order's booking links in the
same approval (crm#1993). check_order_bank_row refuses, before anything is posted, a row that is not this order's payment;
link_order_bank_row links through the link door after posting and answers a refusal instead of raising.

The TS mocked the booking gate, the settlement account and the link door; here the bank row, its cash account and the
verifikat are database rows and all three run for real. A row that cannot be read is an id the database refuses, and a link
that threw is a door that raises after a statement the database refused."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_transaction, refuse, replica
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.order_rows import insert_order
from api.transactions import link_journal_entry
from api.webshop_orders.book_order import book_webshop_order
from api.webshop_orders.order_bank_row import check_order_bank_row, link_order_bank_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DAY = date(2026, 11, 17)


def line(account: str, debit: str | int = 0, credit: str | int = 0, **columns: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": Decimal(debit), "credit_amount": Decimal(credit), **columns}


SWISH_LINES = [line("1930", 2798), line("3001", credit="2238.4"), line("2611", credit="559.6")]


def order(**overrides: Any) -> dict[str, Any]:
  return {"id": "order-1", "row_type": "order", "currency": "SEK", "total": Decimal(2798), "total_sek": Decimal(2798), **overrides}


REFUND = order(row_type="refund", total=Decimal(-768), total_sek=Decimal(-768))
EUR_ORDER = order(currency="EUR", total=Decimal(100), total_sek=Decimal(1150))


class Bank:
  """The test user's company with a 2026 period, the accounts of the lines and the cash account on 1930."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID, cash: UUID) -> None:
    self.session, self.company, self.user, self.period, self.cash = session, company, user, period, cash

  async def cash_account(self, ledger_account: str, **columns: Any) -> UUID:
    return await insert_cash_account(self.session, self.company, ledger_account=ledger_account, **columns)

  async def feed_row(self, amount: int = 2798, **columns: Any) -> UUID:
    values = {"cash_account_id": self.cash, "tx_date": DAY, "description": "Swish 20769", **columns}
    return await insert_transaction(self.session, self.company, self.user.id, amount=amount, **values)

  async def voucher(self) -> UUID:
    lines = [("1930", 2798, 0), ("3001", 0, Decimal("2238.4")), ("2611", 0, Decimal("559.6"))]
    return (await insert_entry(self.session, self.company, self.user.id, self.period, lines, entry_date=DAY, voucher_number=12))[0]

  async def check(self, transaction: Any, of: dict[str, Any] | None = None, lines: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return await check_order_bank_row(self.session, self.company, of or order(), SWISH_LINES if lines is None else lines, str(transaction))

  async def link(self, transaction: UUID, entry: UUID) -> dict[str, Any]:
    return await link_order_bank_row(self.session, self.company, self.user.id, str(transaction), str(entry))

  async def pointer(self, transaction: UUID) -> UUID | None:
    return (await row(self.session, "transactions", transaction))["journal_entry_id"]


@pytest_asyncio.fixture
async def bank(session: AsyncSession, company: UUID, user: User) -> Bank:
  period = await insert_period(session, company, user.id)
  for account in ("1686", "1930", "1931", "2611", "3001"):
    await insert_account(session, company, user.id, account)
  return Bank(session, company, user, period, await insert_cash_account(session, company))


def refusal(result: dict[str, Any], code: str) -> dict[str, Any]:
  assert (result["ok"], result.get("code")) == (False, code)
  return result["details"]


class TestCheckOrderBankRow:
  async def test_answers_the_row_the_approver_sees_for_an_unbooked_row_that_is_the_orders_payment(self, bank: Bank) -> None:
    transaction = await bank.feed_row()
    assert await bank.check(transaction) == {
      "ok": True,
      "row": {
        "transaction_id": str(transaction),
        "date": "2026-11-17",
        "amount": 2798,
        "currency": "SEK",
        "description": "Swish 20769",
        "account_number": "1930",
      },
    }

  async def test_names_the_merchant_before_the_description(self, bank: Bank) -> None:
    assert (await bank.check(await bank.feed_row(merchant_name="Anna Kund")))["row"]["description"] == "Anna Kund"

  async def test_takes_a_stripe_charge_on_1686_for_an_order_booked_against_1686(self, bank: Bank) -> None:
    transaction = await bank.feed_row(1438, cash_account_id=await bank.cash_account("1686"))
    lines = [line("1686", 1438), line("3001", credit="1150.4"), line("2611", credit="287.6")]
    result = await bank.check(transaction, order(total=Decimal(1438), total_sek=Decimal(1438)), lines)
    assert result["ok"]
    assert (result["row"]["account_number"], result["row"]["amount"]) == ("1686", 1438)

  async def test_takes_a_refund_paid_out_from_the_account(self, bank: Bank) -> None:
    lines = [line("3001", "614.4"), line("2611", "153.6"), line("1930", credit=768)]
    result = await bank.check(await bank.feed_row(-768), REFUND, lines)
    assert result["ok"]
    assert result["row"]["amount"] == -768

  async def test_refuses_a_row_outside_the_company(self, bank: Bank, session: AsyncSession, user: User) -> None:
    elsewhere = await insert_transaction(session, await make_company(session, user), user.id, amount=2798, tx_date=DAY)
    for transaction in (elsewhere, uuid4()):
      assert refusal(await bank.check(transaction), "TX_CATEGORIZE_TX_NOT_FOUND") == {"transaction_id": str(transaction)}

  async def test_refuses_when_the_row_cannot_be_read(self, bank: Bank) -> None:
    assert refusal(await bank.check("no-uuid"), "BANK_ROW_READ_FAILED") == {"transaction_id": "no-uuid"}

  async def test_refuses_a_row_a_posted_verifikat_already_books_or_links_naming_it(self, bank: Bank) -> None:
    transaction, entry = await bank.feed_row(), await bank.voucher()
    assert (await bank.link(transaction, entry))["linked"]
    details = refusal(await bank.check(transaction), "LINK_TX_TX_ALREADY_LINKED")
    assert details == {"transaction_id": str(transaction), "journal_entry_id": str(entry), "voucher": "A12", "via": "reconciliation"}

  async def test_refuses_a_row_a_samlingsverifikat_links(self, bank: Bank) -> None:
    transaction, entry = await bank.feed_row(), await bank.voucher()
    async with replica(bank.session):
      await insert(
        bank.session,
        "transaction_voucher_links",
        user_id=bank.user.id,
        company_id=bank.company,
        transaction_id=transaction,
        journal_entry_id=entry,
        allocated_amount=2798,
        role="bank_line",
      )
    details = refusal(await bank.check(transaction), "LINK_TX_TX_ALREADY_LINKED")
    assert (details["journal_entry_id"], details["via"]) == (str(entry), "link")

  async def test_refuses_an_ignored_row_by_the_shared_code(self, bank: Bank) -> None:
    refusal(await bank.check(await bank.feed_row(is_ignored=True)), "BANK_ROW_IGNORED")

  async def test_refuses_a_row_whose_amount_is_not_the_order_total(self, bank: Bank) -> None:
    transaction = await bank.feed_row(2799)
    assert refusal(await bank.check(transaction), "WEBSHOP_ORDER_TRANSACTION_AMOUNT_MISMATCH") == {
      "transaction_id": str(transaction),
      "transaction_amount": 2799,
      "transaction_currency": "SEK",
      "order_total": 2798,
      "order_currency": "SEK",
      "order_total_sek": 2798,
    }

  async def test_refuses_an_incoming_row_for_a_refund(self, bank: Bank) -> None:
    refusal(await bank.check(await bank.feed_row(768), REFUND), "WEBSHOP_ORDER_TRANSACTION_AMOUNT_MISMATCH")

  async def test_compares_a_foreign_order_to_a_kronor_row_on_its_sek_total_and_to_a_row_in_its_own_currency_on_its_total(self, bank: Bank) -> None:
    sek_lines = [line("1930", 1150), line("3001", credit=1150)]
    assert (await bank.check(await bank.feed_row(1150), EUR_ORDER, sek_lines))["ok"]
    refusal(await bank.check(await bank.feed_row(100), EUR_ORDER, sek_lines), "WEBSHOP_ORDER_TRANSACTION_AMOUNT_MISMATCH")

    euros = await bank.cash_account("1931", currency="EUR")
    eur_lines = [line("1931", 1150, currency="EUR", amount_in_currency=Decimal(100), exchange_rate=Decimal("11.5")), line("3001", credit=1150)]
    result = await bank.check(await bank.feed_row(100, currency="EUR", cash_account_id=euros), EUR_ORDER, eur_lines)
    assert result["ok"]
    assert [result["row"][key] for key in ("account_number", "currency", "amount")] == ["1931", "EUR", 100]
    # A line on the account that carries no euro amount cannot be measured against the row.
    details = refusal(
      await bank.check(await bank.feed_row(100, currency="EUR", cash_account_id=euros), EUR_ORDER, [line("1931", 1150), line("3001", credit=1150)]),
      "WEBSHOP_ORDER_TRANSACTION_ACCOUNT_MISMATCH",
    )
    assert details["lines_on_account"] is None
    # A row in a third currency is never the order's payment.
    dollars = await bank.feed_row(100, currency="USD", cash_account_id=None)
    refusal(await bank.check(dollars, EUR_ORDER, eur_lines), "WEBSHOP_ORDER_TRANSACTION_AMOUNT_MISMATCH")

  async def test_refuses_lines_that_book_the_payment_on_another_account_than_the_rows(self, bank: Bank) -> None:
    transaction = await bank.feed_row()
    result = await bank.check(transaction, lines=[line("1686", 2798), *SWISH_LINES[1:]])
    assert refusal(result, "WEBSHOP_ORDER_TRANSACTION_ACCOUNT_MISMATCH") == {
      "transaction_id": str(transaction),
      "account_number": "1930",
      "transaction_amount": 2798,
      "lines_on_account": 0,
    }

  async def test_refuses_lines_that_book_another_amount_or_the_other_direction_on_the_rows_account(self, bank: Bank) -> None:
    transaction = await bank.feed_row()
    partly = [line("1930", 2700), line("6570", 98), *SWISH_LINES[1:]]
    assert refusal(await bank.check(transaction, lines=partly), "WEBSHOP_ORDER_TRANSACTION_ACCOUNT_MISMATCH")["lines_on_account"] == 2700
    reversed_ = [line("1930", credit=2798), line("3001", 2798)]
    refusal(await bank.check(transaction, lines=reversed_), "WEBSHOP_ORDER_TRANSACTION_ACCOUNT_MISMATCH")

  async def test_refuses_a_row_whose_bank_account_is_in_another_currency_than_the_row(self, bank: Bank) -> None:
    euros = await bank.cash_account("1931", currency="EUR")
    async with replica(bank.session):
      transaction = await bank.feed_row(cash_account_id=euros)
    details = refusal(await bank.check(transaction), "BANK_BOOKING_CURRENCY_MISMATCH")
    assert details["reason"].startswith("The transaction is in SEK but its bank account 1931 is in EUR")


class TestLinkOrderBankRow:
  async def test_links_through_the_link_door_with_the_posted_verifikat(self, bank: Bank) -> None:
    transaction, entry = await bank.feed_row(), await bank.voucher()
    assert await bank.link(transaction, entry) == {"transaction_id": str(transaction), "linked": True}
    assert await bank.pointer(transaction) == entry

  async def test_answers_the_link_doors_refusal_with_its_sentence_never_raising(self, bank: Bank) -> None:
    transaction, entry = await bank.feed_row(), await bank.voucher()
    await insert(bank.session, "booking_review_rules", company_id=bank.company, rule_id=uuid4(), version=1, accounts=["3001"], created_by=bank.user.id)
    result = await run_with_actor(CommitActor("api_key"), lambda: bank.link(transaction, entry))
    assert (result["transaction_id"], result["linked"], result["code"]) == (str(transaction), False, "BOOKING_REVIEW_REQUIRED")
    assert result["details"]["transaction_id"] == str(transaction)
    assert result["message_sv"]
    assert result["message_en"]
    assert result["message_sv"] != result["message_en"]
    assert await bank.pointer(transaction) is None

  async def test_answers_a_link_that_raised_as_a_database_failure(self, bank: Bank, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(session: AsyncSession, *_args: Any) -> Any:
      await session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'connection reset'; END $$"))

    transaction, entry = await bank.feed_row(), await bank.voucher()
    monkeypatch.setattr(link_journal_entry, "link_transaction_to_journal_entry", broken)
    result = await bank.link(transaction, entry)
    assert (result["linked"], result["code"], result["details"]) == (False, "LINK_TX_DB_ERROR", {"reason": "connection reset"})
    # The verifikat posted before it still stands in the same transaction.
    assert (await row(bank.session, "journal_entries", entry))["status"] == "posted"


class TestBookWebshopOrderWithItsBankRow:
  """Not in the TS file: book_webshop_order's `transaction_id`, checked before the posting and linked after it."""

  async def book(self, bank: Bank, order_id: UUID, transaction: UUID) -> dict[str, Any]:
    input_ = {
      "fiscal_period_id": str(bank.period),
      "entry_date": DAY.isoformat(),
      "description": "Order 20769 (Swish)",
      "lines": [line("1930", 500), line("3001", credit=400), line("2611", credit=100)],
    }
    return await book_webshop_order(bank.session, bank.company, bank.user.id, str(order_id), input_, transaction_id=str(transaction))

  async def test_books_the_order_and_links_the_row(self, bank: Bank) -> None:
    transaction, order_id = await bank.feed_row(500), await insert_order(bank.session, bank.company, bank.user)
    outcome = await self.book(bank, order_id, transaction)
    assert outcome["ok"]
    assert outcome["transaction_link"] == {"transaction_id": str(transaction), "linked": True}
    assert str(await bank.pointer(transaction)) == outcome["journal_entry_id"]

  async def test_a_refused_row_posts_nothing(self, bank: Bank) -> None:
    transaction, order_id = await bank.feed_row(501), await insert_order(bank.session, bank.company, bank.user)
    outcome = await self.book(bank, order_id, transaction)
    assert (outcome["ok"], outcome["kind"], outcome["code"]) == (False, "bank_row_refused", "WEBSHOP_ORDER_TRANSACTION_AMOUNT_MISMATCH")
    assert (await row(bank.session, "webshop_orders", order_id))["journal_entry_id"] is None

  async def test_a_link_that_fails_leaves_the_booking_standing(self, bank: Bank) -> None:
    transaction, order_id = await bank.feed_row(500), await insert_order(bank.session, bank.company, bank.user)
    async with refuse(bank.session, "transactions"):
      outcome = await self.book(bank, order_id, transaction)
    assert outcome["ok"]
    assert (outcome["transaction_link"]["linked"], outcome["transaction_link"]["code"]) == (False, "LINK_TX_DB_ERROR")
    assert (await row(bank.session, "journal_entries", outcome["journal_entry_id"]))["status"] == "posted"
    assert await bank.pointer(transaction) is None
