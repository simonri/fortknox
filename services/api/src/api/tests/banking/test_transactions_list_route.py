"""Port of src/app/api/transactions/__tests__/route.test.ts (9): GET /transactions.

The TS queued the list's rows and spied on the PostgREST builder calls. Here the rows are inserted and the filters
are observed by which rows come back: the `.is('journal_entry_id', null)` of unmatched=true drops a booked row, the
`.not(...)` of reconciled=true an unbooked one, the currency and date `.eq`/`.gte`/`.lte` the rows outside them.
"""

from datetime import date
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def tx(session: AsyncSession, company: UUID, user: User, **columns: object) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, **columns)


async def link(session: AsyncSession, company: UUID, user: User, tx_id: UUID, journal_entry_id: UUID) -> None:
  async with replica(session):
    await session.execute(
      text("""
        INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
        VALUES (:u, :c, :t, :je, 100, 'bank_line')
      """),
      {"u": user.id, "c": company, "t": tx_id, "je": journal_entry_id},
    )


class TestListTransactions:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", "/transactions")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_transactions_for_the_active_company_with_has_more_false_when_below_the_cap(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    first = await tx(session, company, user, amount=-100, tx_date=date(2026, 3, 2))
    await tx(session, company, user, amount=250, tx_date=date(2026, 3, 1))
    res = await client.get("/transactions")
    assert res.status_code == 200
    body = res.json()
    assert len(body["data"]) == 2
    assert body["data"][0]["id"] == str(first)
    assert body["has_more"] is False
    assert body["limit"] == 500

  async def test_signals_has_more_true_and_truncates_to_the_cap_when_more_rows_exist(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await session.execute(
      text("""
        INSERT INTO transactions (user_id, company_id, date, description, amount, currency)
        SELECT :u, :c, DATE '2026-01-01' + (i % 300), 'Rad ' || i, i + 1, 'SEK' FROM generate_series(0, 500) AS i
      """),
      {"u": user.id, "c": company},
    )
    res = await client.get("/transactions")
    assert res.status_code == 200
    body = res.json()
    assert len(body["data"]) == 500
    assert body["has_more"] is True
    assert body["limit"] == 500

  async def test_filters_by_unmatched_true(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    open_row = await tx(session, company, user)
    await tx(session, company, user, journal_entry_id=uuid4())
    res = await client.get("/transactions?unmatched=true")
    assert [r["id"] for r in res.json()["data"]] == [str(open_row)]

  async def test_hides_rows_anchored_only_through_transaction_voucher_links_from_unmatched_true(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    open_row = await tx(session, company, user, tx_date=date(2026, 3, 2))
    split = await tx(session, company, user, tx_date=date(2026, 3, 1))
    await link(session, company, user, split, uuid4())
    res = await client.get("/transactions?unmatched=true")
    assert res.status_code == 200
    assert [r["id"] for r in res.json()["data"]] == [str(open_row)]
    assert res.json()["has_more"] is False

  async def test_embeds_transaction_voucher_links_in_every_mode_so_a_split_row_can_be_told_from_an_unbooked_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    split = await tx(session, company, user)
    je_200, je_201 = uuid4(), uuid4()
    await link(session, company, user, split, je_200)
    await link(session, company, user, split, je_201)
    res = await client.get("/transactions")
    assert res.status_code == 200
    row = res.json()["data"][0]
    assert sorted(entry["journal_entry_id"] for entry in row["transaction_voucher_links"]) == sorted([str(je_200), str(je_201)])
    assert {entry["role"] for entry in row["transaction_voucher_links"]} == {"bank_line"}

  async def test_filters_by_reconciled_true(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await tx(session, company, user)
    booked = await tx(session, company, user, journal_entry_id=uuid4())
    # No is_ignored filter rides along in reconciled mode: an ignored booked row would still list (none exists).
    res = await client.get("/transactions?reconciled=true")
    assert [r["id"] for r in res.json()["data"]] == [str(booked)]

  async def test_applies_currency_date_from_and_date_to_filters(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    kept = await tx(session, company, user, tx_date=date(2024, 6, 1))
    await tx(session, company, user, tx_date=date(2023, 12, 31))
    await tx(session, company, user, tx_date=date(2025, 1, 1))
    await tx(session, company, user, tx_date=date(2024, 6, 1), currency="EUR")
    res = await client.get("/transactions?currency=SEK&date_from=2024-01-01&date_to=2024-12-31")
    assert res.status_code == 200, res.text
    assert [r["id"] for r in res.json()["data"]] == [str(kept)]

  async def test_returns_500_when_the_query_errors(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    # The TS queued `{ error: { message: 'boom' } }` for the list query; here the list query itself fails.
    await session.execute(text("ALTER TABLE transactions RENAME COLUMN reference TO reference_gone"))
    res = await client.get("/transactions")
    assert res.status_code == 500
    assert res.json()["error"] == "Något gick fel. Försök igen, och kontakta support om det fortsätter."

  async def test_refuses_a_currency_with_a_trailing_newline_as_the_ts_regex_does(self, client: httpx.AsyncClient, company: UUID) -> None:
    # Port review: JS /^[A-Z]{3}$/.test('SEK\n') is false; Python's `$` matches before a final newline, so the guard
    # is a fullmatch.
    res = await client.get("/transactions", params={"currency": "SEK\n"})
    assert res.status_code == 400
    assert res.json() == {"error": "Ogiltig valutakod"}


class TestCreateTransaction:
  """POST /transactions has no TS case; one round trip pins the insert and its defaults."""

  async def test_creates_a_row_typed_in_by_hand(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/transactions", json={"date": "2026-03-01", "description": "Kontant", "amount": 100, "currency": "SEK"})
    assert res.status_code == 201, res.text
    data = res.json()["data"]
    assert (data["date"], data["description"], data["amount"], data["category"], data["notes"], data["is_business"]) == (
      "2026-03-01",
      "Kontant",
      100,
      "uncategorized",
      "",
      None,
    )
