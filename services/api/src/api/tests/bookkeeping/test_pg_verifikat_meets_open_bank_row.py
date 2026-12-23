"""Port of tests/pg/verifikat-meets-open-bank-row.pg.test.ts: a verifikat that comes to book a bank row the bank feed
brought in already links that row, through every door that gives it the bank movement, on real Postgres:

- an inbox underlag booked on the person's own lines with no bank row named ("Bokför direkt");
- the same door against a named bank row, for a line on another bank-fed account (one leg of a transfer between own
  accounts): that account's open row (link_other_account_rows), the named row claimed by the door;
- an inline rättelse that adds the line on the bank account, from the voucher page (POST
  /bookkeeping/journal-entries/{id}/strike-lines) and from v1 or an approved agent proposal (journal-entries.strike-lines);
- an inline rättelse that moves the date onto the row's (journal-entries.correct-metadata).

A verifikat somebody once unlinked from a bank row (koppla bort) is left to a person: a later rättelse does not link it
again. The rule is the bank matcher's own (api.reconciliation.voucher_bank_link), which runs for real here: the same
amount on the same date links, and two rows that fit equally are left for a person to pick.

needs_stub: Bokför direkt's meeting is in agent's bookInboxItemDirectly, and the two operations are agent's too. The date
rättelse and the unlinked verifikat, which the TS drove through the operations only, also run through the voucher page's
routes, which take the same step and are ported.
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.agent.service import JOURNAL_ENTRIES_CORRECT_METADATA, JOURNAL_ENTRIES_STRIKE_LINES
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.fiscal_year_service import OperationContext
from api.models.user import User
from api.reconciliation.bank_reconciliation import unlink_reconciliation
from api.settings import settings
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.journal_fixtures import ledger
from api.tests.fixtures.pg import Seeded, insert_cash_account, insert_transaction, scalar
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/journal-entries"
BANK_DATE = "2026-03-10"
A_PERSON = CommitActor(type="user")
BOOK_DIRECT = pytest.mark.needs_stub("api.agent.service.book_inbox_item_directly")
STRIKE_OPERATION = pytest.mark.needs_stub("api.agent.service.JOURNAL_ENTRIES_STRIKE_LINES")
METADATA_OPERATION = pytest.mark.needs_stub("api.agent.service.JOURNAL_ENTRIES_CORRECT_METADATA")

NOT_LINKED = {"journal_entry_id": None, "reconciliation_method": None, "potential_journal_entry_id": None}

type Line = tuple[str, int, int]


@dataclass
class Books:
  client: httpx.AsyncClient
  session: AsyncSession
  s: Seeded
  cash: UUID

  async def open_row(self, amount: int, *, cash: UUID | None = None, description: str = "Kortköp") -> UUID:
    """A row the bank feed brought in, still under Att bokföra."""
    return await insert_transaction(
      self.session,
      self.s.company_id,
      self.s.user_id,
      amount=amount,
      transaction_date=date.fromisoformat(BANK_DATE),
      description=description,
      cash_account_id=cash or self.cash,
    )

  async def row_state(self, tx: UUID) -> dict[str, Any]:
    rows = await self.session.execute(
      text("SELECT journal_entry_id::text, reconciliation_method, potential_journal_entry_id::text FROM transactions WHERE id = :id"), {"id": tx}
    )
    return dict(rows.mappings().one())

  async def expect_linked(self, tx: UUID, entry: str) -> None:
    state = await self.row_state(tx)
    assert (state["journal_entry_id"], state["reconciliation_method"]) == (entry, "auto_exact")

  async def expect_match_logged(self, tx: UUID, entry: str) -> None:
    """The behandlingshistorik row every link the matcher makes leaves."""
    count = await scalar(
      self.session,
      "SELECT count(*) FROM payment_match_log WHERE transaction_id = :tx AND action = 'matched' AND new_state->>'journal_entry_id' = :je",
      tx=tx,
      je=entry,
    )
    assert count == 1, "the link is in the behandlingshistorik"

  async def typed_voucher(self, entry_date: str, rows: list[Line]) -> str:
    """A verifikat typed in the voucher form (POST /bookkeeping/journal-entries)."""
    response = await self.client.post(
      URL,
      json={"fiscal_period_id": str(self.s.fiscal_period_id), "entry_date": entry_date, "description": "Inköp företagskort", "lines": lines(rows)},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"]

  async def inbox_receipt(self, total: int) -> UUID:
    """An underlag in the inbox, matched to no bank row."""
    item = uuid4()
    await self.session.execute(
      text("INSERT INTO invoice_inbox_items (id, company_id, user_id, extracted_data) VALUES (:id, :c, :u, CAST(:reading AS jsonb))"),
      {
        "id": item,
        "c": self.s.company_id,
        "u": self.s.user_id,
        "reading": json.dumps({"documentKind": "receipt", "totals": {"total": total}, "invoice": {"currency": "SEK"}}),
      },
    )
    return item

  async def book_directly(self, item: UUID, description: str, rows: list[Line], **named: str) -> str:
    ctx, _, _ = make_ctx(self.session, self.s.company_id, self.s.user_id)
    body = {**named, "fiscal_period_id": str(self.s.fiscal_period_id), "entry_date": BANK_DATE, "description": description, "lines": lines(rows)}
    request = make_request("POST", f"/items/{item}/book-direct", body, query={"_id": str(item)})
    response = await run_with_actor(A_PERSON, lambda: route("POST", "/items/:id/book-direct")(request, ctx))
    assert response.status_code == 200, body_of(response)
    return body_of(response)["data"]["journal_entry"]["id"]

  async def by_route(self, entry: str, action: str, body: dict[str, Any]) -> None:
    response = await self.client.post(f"{URL}/{entry}/{action}", json=body)
    assert response.status_code == 200, response.text

  async def by_operation(self, operation: Any, entry: str, body: dict[str, Any]) -> None:
    ctx = OperationContext(session=self.session, company_id=self.s.company_id, user_id=self.s.user_id, log=structlog.get_logger())
    outcome = await run_with_actor(A_PERSON, lambda: operation.run(ctx, {"journal_entry_id": entry, **body}, dry_run=False))
    assert outcome.ok, outcome


def lines(rows: list[Line]) -> list[dict[str, Any]]:
  return [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in rows]


type Door = Callable[[Books, str, dict[str, Any]], Awaitable[None]]


async def strike_on_the_voucher_page(books: Books, entry: str, body: dict[str, Any]) -> None:
  await books.by_route(entry, "strike-lines", body)


async def strike_by_operation(books: Books, entry: str, body: dict[str, Any]) -> None:
  await books.by_operation(JOURNAL_ENTRIES_STRIKE_LINES, entry, body)


async def redate_on_the_voucher_page(books: Books, entry: str, body: dict[str, Any]) -> None:
  await books.by_route(entry, "correct-metadata", body)


async def redate_by_operation(books: Books, entry: str, body: dict[str, Any]) -> None:
  await books.by_operation(JOURNAL_ENTRIES_CORRECT_METADATA, entry, body)


STRIKE_DOORS = [
  pytest.param(strike_on_the_voucher_page, id="the voucher page"),
  pytest.param(strike_by_operation, id="v1 and an approved agent proposal", marks=STRIKE_OPERATION),
]
METADATA_DOORS = [
  pytest.param(redate_on_the_voucher_page, id="the voucher page"),
  pytest.param(redate_by_operation, id="journal-entries.correct-metadata", marks=METADATA_OPERATION),
]


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)
  monkeypatch.setattr(settings, "POSTING_EVENTS", "")


@pytest_asyncio.fixture
async def books(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> Books:
  s = await ledger(session, user, company, "1940", "2330", "2640", "2641", "5410", "5420")
  return Books(client, session, s, await insert_cash_account(session, company, "1930", is_primary=True))


RECEIPT: list[Line] = [("6110", 1200, 0), ("2641", 300, 0), ("1930", 0, 1500)]


@BOOK_DIRECT
class TestBokforDirektWithNoBankRowNamedLinksTheOpenRowItsVerifikatBooks:
  async def test_the_same_amount_on_the_same_date(self, books: Books) -> None:
    row = await books.open_row(-1500)
    entry = await books.book_directly(await books.inbox_receipt(1500), "Kontorsmaterial", RECEIPT)
    await books.expect_linked(row, entry)
    await books.expect_match_logged(row, entry)

  async def test_leaves_two_rows_that_fit_equally_for_a_person_to_pick(self, books: Books) -> None:
    rows = [await books.open_row(-1500), await books.open_row(-1500)]
    await books.book_directly(await books.inbox_receipt(1500), "Kontorsmaterial", RECEIPT)
    assert [await books.row_state(row) for row in rows] == [NOT_LINKED, NOT_LINKED]


@BOOK_DIRECT
class TestBokforDirektAgainstANamedBankRowLinksTheOpenRowOnTheOtherBankFedAccount:
  async def test_a_transfer_to_the_savings_account_booked_from_its_1930_row_takes_the_open_1940_row_too(self, books: Books) -> None:
    savings = await insert_cash_account(books.session, books.s.company_id, "1940")
    row_1930 = await books.open_row(-5000)
    row_1940 = await books.open_row(5000, cash=savings, description="Överföring")

    entry = await books.book_directly(
      await books.inbox_receipt(5000), "Överföring till sparkontot", [("1940", 5000, 0), ("1930", 0, 5000)], transaction_id=str(row_1930)
    )

    assert (await books.row_state(row_1930))["journal_entry_id"] == entry
    await books.expect_linked(row_1940, entry)
    await books.expect_match_logged(row_1940, entry)


# The card purchase as typed: on the credit account, no line on the bank account yet.
CARD_PURCHASE: list[Line] = [("5410", 1000, 0), ("2640", 250, 0), ("2330", 0, 1250)]
# Its payment from the bank account, added by the rättelse.
PAYMENT_FROM_BANK: list[Line] = [("2330", 1250, 0), ("1930", 0, 1250)]


class TestALineRattelseThatGivesAVerifikatItsBankLineLinksTheOpenRowItNowBooks:
  @pytest.mark.parametrize("strike", STRIKE_DOORS)
  async def test_the_door(self, books: Books, strike: Door) -> None:
    row = await books.open_row(-1250)
    entry = await books.typed_voucher(BANK_DATE, CARD_PURCHASE)
    # Posted with no line on the bank account: nothing for the row yet.
    assert (await books.row_state(row))["journal_entry_id"] is None

    await strike(books, entry, {"strike_line_ids": [], "lines": lines(PAYMENT_FROM_BANK)})

    await books.expect_linked(row, entry)
    await books.expect_match_logged(row, entry)


class TestADateRattelseOntoTheRowsDateLinksTheOpenRowTheVerifikatBooks:
  @pytest.mark.parametrize("redate", METADATA_DOORS)
  async def test_the_door(self, books: Books, redate: Door) -> None:
    row = await books.open_row(-500)
    # Typed nine days off: beyond the matcher's reach, so the row stays open.
    entry = await books.typed_voucher("2026-03-01", [("6110", 400, 0), ("2641", 100, 0), ("1930", 0, 500)])
    assert await books.row_state(row) == NOT_LINKED

    await redate(books, entry, {"entry_date": BANK_DATE})

    await books.expect_linked(row, entry)


class TestAVerifikatSomebodyOnceUnlinkedFromABankRowIsLeftToAPerson:
  @pytest.mark.parametrize("strike", STRIKE_DOORS)
  async def test_a_later_line_rattelse_does_not_link_it_again(self, books: Books, strike: Door) -> None:
    row = await books.open_row(-500)
    entry = await books.typed_voucher(BANK_DATE, [("5410", 400, 0), ("2640", 100, 0), ("1930", 0, 500)])
    # The voucher form's own meeting linked it; the person unlinked it.
    assert (await books.row_state(row))["journal_entry_id"] == entry
    unlinked = await unlink_reconciliation(books.session, books.s.company_id, str(row), books.s.user_id)
    assert unlinked["success"], unlinked

    # A rättelse of the cost account only.
    cost_line = await scalar(
      books.session,
      "SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid) AND account_number = '5410'",
      je=entry,
    )
    await strike(books, entry, {"strike_line_ids": [cost_line], "lines": lines([("5420", 400, 0)])})

    assert await books.row_state(row) == NOT_LINKED
