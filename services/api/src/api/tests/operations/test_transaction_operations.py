"""The bank transaction operations (src/lib/operations/transactions.ts) called as a door calls them, on real rows. Their TS tests go through
the v1 routes and the MCP server, which public_api and mcp port (match-batch-bank-payment.test.ts apart); the rules themselves are covered by
tests/banking."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.operations.transactions import (
  TRANSACTIONS_BULK_BOOK,
  TRANSACTIONS_DELETE,
  TRANSACTIONS_LINK_JOURNAL_ENTRY,
  TRANSACTIONS_REFRESH_EXCHANGE_RATE,
  TRANSACTIONS_UPDATE,
)
from api.operations.types import Operation, OperationOutcome
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import company as company
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.banking.match_fakes import insert_invoice
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.tests.operations.door import Door
from api.transactions import manage
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ON = date(2026, 5, 12)


class Bank(Door):
  async def row(self, amount: Any = -100, **columns: Any) -> str:
    async with replica(self.session):
      return str(await insert_transaction(self.session, self.company_id, self.user_id, amount=Decimal(str(amount)), tx_date=ON, **columns))

  async def voucher(self, lines: Any, *, day: date = ON, number: int = 7) -> str:
    period = await insert_period(self.session, self.company_id, self.user_id)
    entry, _ = await insert_entry(self.session, self.company_id, self.user_id, period, lines, entry_date=day, voucher_number=number)
    return str(entry)

  async def column(self, row: str, column: str) -> Any:
    return (await self.session.execute(text(f"SELECT {column} FROM transactions WHERE id = :id"), {"id": row})).scalar_one_or_none()


@pytest_asyncio.fixture
async def bank(session: AsyncSession, company: UUID, user: User) -> Bank:
  await set_settings(session, company, accounting_method="accrual")
  return Bank(session, company, user.id)


def refused(operation: Operation, outcome: OperationOutcome, code: str) -> None:
  assert (outcome.ok, outcome.code) == (False, code)
  assert code in operation.error_codes


class TestDelete:
  async def test_previews_then_deletes_a_row_typed_in_by_hand(self, bank: Bank) -> None:
    row = await bank.row()
    dry = await bank.call(TRANSACTIONS_DELETE, {"transaction_id": row}, dry_run=True)
    assert (dry.ok, dry.preview["would_delete"]) == (True, True)
    assert await bank.column(row, "id") is not None
    done = await bank.call(TRANSACTIONS_DELETE, {"transaction_id": row})
    assert done.data == {"transaction_id": row, "deleted": True}
    assert await bank.column(row, "id") is None

  async def test_refuses_a_row_of_nobodys_and_one_from_a_bank_file(self, bank: Bank) -> None:
    refused(TRANSACTIONS_DELETE, await bank.call(TRANSACTIONS_DELETE, {"transaction_id": str(uuid4())}), "TX_CATEGORIZE_TX_NOT_FOUND")
    imported = await bank.row(import_source="bank_file")
    refused(TRANSACTIONS_DELETE, await bank.call(TRANSACTIONS_DELETE, {"transaction_id": imported}), "TRANSACTION_DELETE_IMPORTED")


class TestUpdate:
  async def test_edits_the_title_and_leaves_the_account_alone(self, bank: Bank) -> None:
    account = await insert_cash_account(bank.session, bank.company_id)
    row = await bank.row(cash_account_id=account)
    done = await bank.call(TRANSACTIONS_UPDATE, {"transaction_id": row, "description": " Lunch med kund "})
    assert (done.data["id"], done.data["description"], done.data["cash_account_id"]) == (row, "Lunch med kund", str(account))
    assert done.data["title_edited_at"] is not None

  async def test_moves_the_row_to_the_account_named(self, bank: Bank) -> None:
    source = await insert_cash_account(bank.session, bank.company_id)
    target = await insert_cash_account(bank.session, bank.company_id, ledger_account="1931")
    row = await bank.row(cash_account_id=source)
    done = await bank.call(TRANSACTIONS_UPDATE, {"transaction_id": row, "account_number": "1931"})
    assert (done.data["cash_account_id"], done.data["title_edited_at"]) == (str(target), None)
    unknown = await bank.call(TRANSACTIONS_UPDATE, {"transaction_id": row, "account_number": "1939"}, dry_run=True)
    refused(TRANSACTIONS_UPDATE, unknown, "TRANSACTION_MOVE_UNKNOWN_ACCOUNT")


class TestRefreshExchangeRate:
  async def test_answers_a_row_that_needs_none_as_it_is(self, bank: Bank) -> None:
    row = await bank.row(-100)
    done = await bank.call(TRANSACTIONS_REFRESH_EXCHANGE_RATE, {"transaction_id": row})
    assert done.data == {
      "transaction_id": row,
      "currency": "SEK",
      "amount": -100,
      "amount_sek": None,
      "exchange_rate": None,
      "exchange_rate_date": None,
      "refreshed": False,
    }

  async def test_stores_and_answers_riksbankens_rate(self, bank: Bank, monkeypatch: pytest.MonkeyPatch) -> None:
    async def rate(*_args: Any) -> dict[str, Any]:
      return {"rate": Decimal("11.504"), "date": "2026-05-12"}

    monkeypatch.setattr(manage, "fetch_exchange_rate", rate)
    row = await bank.row(-100, currency="EUR")
    dry = await bank.call(TRANSACTIONS_REFRESH_EXCHANGE_RATE, {"transaction_id": row}, dry_run=True)
    assert (dry.preview["needs_rate"], await bank.column(row, "exchange_rate")) == (True, None)
    done = await bank.call(TRANSACTIONS_REFRESH_EXCHANGE_RATE, {"transaction_id": row})
    assert (done.data["amount_sek"], done.data["exchange_rate"], done.data["exchange_rate_date"]) == (-1150.4, 11.504, "2026-05-12")
    assert done.data["refreshed"] is True


class TestLinkJournalEntry:
  async def test_the_dry_run_answers_the_link_and_what_it_read_and_the_commit_writes_it(self, bank: Bank) -> None:
    row = await bank.row(1000, description="Inbetalning")
    body = {"transaction_id": row, "journal_entry_id": await bank.voucher([("1930", 1000, 0), ("1510", 0, 1000)], day=date(2026, 5, 14))}
    dry = await bank.call(TRANSACTIONS_LINK_JOURNAL_ENTRY, body, dry_run=True)
    data = {**body, "voucher_label": "A-7", "invoice_id": None, "invoice_status": None, "paid_amount": None, "remaining_amount": None}
    assert dry.preview == {
      **data,
      "transaction_description": "Inbetalning",
      "transaction_amount": 1000,
      "transaction_currency": "SEK",
      "transaction_date": "2026-05-12",
      "voucher_date": "2026-05-14",
      "invoice_number": None,
    }
    assert await bank.column(row, "journal_entry_id") is None
    assert (await bank.call(TRANSACTIONS_LINK_JOURNAL_ENTRY, body)).data == data
    assert str(await bank.column(row, "journal_entry_id")) == body["journal_entry_id"]
    refused(TRANSACTIONS_LINK_JOURNAL_ENTRY, await bank.call(TRANSACTIONS_LINK_JOURNAL_ENTRY, body), "LINK_TX_TX_ALREADY_LINKED")

  async def test_settles_the_invoice_named(self, bank: Bank) -> None:
    row = await bank.row(400)
    voucher = await bank.voucher([("1930", 400, 0), ("1510", 0, 400)])
    invoice = str(await insert_invoice(bank.session, bank.company_id, bank.user_id, total=1000, invoice_number="F-9"))
    done = await bank.call(TRANSACTIONS_LINK_JOURNAL_ENTRY, {"transaction_id": row, "journal_entry_id": voucher, "invoice_id": invoice})
    assert (done.data["invoice_id"], done.data["invoice_status"]) == (invoice, "partially_paid")
    assert (done.data["paid_amount"], done.data["remaining_amount"]) == (400, 600)

  async def test_a_database_error_reaches_the_door_as_the_error_it_was(self, bank: Bank, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.operations import transactions

    for details, said in (({"reason": "timeout"}, "timeout"), (None, "Database error")):

      async def failed(*_args: Any, answer: Any = details, **_kwargs: Any) -> Any:
        return {"ok": False, "code": "LINK_TX_DB_ERROR", "details": answer}

      monkeypatch.setattr(transactions, "link_transaction_to_journal_entry", failed)
      outcome = await bank.call(TRANSACTIONS_LINK_JOURNAL_ENTRY, {"transaction_id": str(uuid4()), "journal_entry_id": str(uuid4())})
      assert (outcome.ok, outcome.code, str(outcome.error)) == (False, "UNKNOWN_ERROR", said)


class TestBulkBook:
  async def test_the_dry_run_answers_the_lines_and_the_commit_books_one_verifikat(self, bank: Bank) -> None:
    await insert_period(bank.session, bank.company_id, bank.user_id)
    account = await insert_cash_account(bank.session, bank.company_id)
    for number in ("1930", "3001"):
      await insert_account(bank.session, bank.company_id, bank.user_id, number)
    rows = [await bank.row(amount, cash_account_id=account, description="Swish") for amount in (100, 150.5)]
    body = {
      "tx_ids": rows,
      "entry_description": "Swish-försäljning",
      "manual_lines": [
        {"account_number": "1930", "debit_amount": 250.5, "credit_amount": 0},
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 250.5},
      ],
    }
    dry = await bank.call(TRANSACTIONS_BULK_BOOK, body, dry_run=True)
    assert (dry.ok, dry.preview["tx_sum"], dry.preview["mode"]) == (True, Decimal("250.5"), "create_new")
    assert [line["account_number"] for line in dry.preview["lines"]] == ["1930", "3001"]
    assert TRANSACTIONS_BULK_BOOK.mcp is not None
    assert TRANSACTIONS_BULK_BOOK.mcp.stage is not None
    assert TRANSACTIONS_BULK_BOOK.mcp.stage.title(body, dry.preview) == "Samlingsverifikation +250,50 SEK 2026-05-12: Swish (+1 till)"
    assert await bank.column(rows[0], "journal_entry_id") is None

    done = await bank.call(TRANSACTIONS_BULK_BOOK, body)
    assert (done.data["mode"], done.data["linked_tx_count"], done.data["tx_sum"]) == ("create_new", 2, 250.5)
    links = await bank.session.execute(
      text("SELECT transaction_id, journal_entry_id FROM transaction_voucher_links WHERE company_id = :c"), {"c": bank.company_id}
    )
    assert {(str(row), str(entry)) for row, entry in links} == {(row, done.data["journal_entry_id"]) for row in rows}

  async def test_refuses_rows_it_cannot_find_naming_them_to_an_agent(self, bank: Bank) -> None:
    missing = str(uuid4())
    outcome = await bank.call(TRANSACTIONS_BULK_BOOK, {"tx_ids": [missing], "existing_journal_entry_id": str(uuid4())}, dry_run=True)
    refused(TRANSACTIONS_BULK_BOOK, outcome, "BULK_BOOK_TXS_NOT_FOUND")
    assert TRANSACTIONS_BULK_BOOK.mcp is not None
    assert TRANSACTIONS_BULK_BOOK.mcp.stage is not None
    assert TRANSACTIONS_BULK_BOOK.mcp.stage.refusal is not None
    told = TRANSACTIONS_BULK_BOOK.mcp.stage.refusal({"code": outcome.code, "details": outcome.details}, {}, None)
    assert f"bank transactions: {missing}." in str(told)
