"""Port of src/app/api/transactions/__tests__/route.test.ts (24): GET and POST /transactions.

The TS queued the list's rows and spied on the PostgREST builder calls. Here the rows are inserted and the filters
are observed by which rows come back: the `.is('journal_entry_id', null)` of unmatched=true drops a booked row, the
is_booked filter of reconciled=true an unbooked one, the currency and date `.eq`/`.gte`/`.lte` the rows outside them, and
the search and cursor `.or()` the rows they leave out.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row, insert_cash_account, insert_transaction, replica
from api.tests.ledger.conftest import anonymous
from api.tests.port_manifest import behind_pin
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AT_PIN = behind_pin("files", "src/app/api/transactions/route.ts", "the list over open_bank_rows with search and cursor, the default account on create")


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


def row_id(n: int) -> UUID:
  return UUID(f"00000000-0000-4000-8000-{n:012x}")


class TestListTransactions:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", "/transactions")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  @AT_PIN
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
    assert body["next"] is None

  @AT_PIN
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
    # The next page starts after the last row answered, not after the extra one read.
    last = body["data"][-1]
    assert body["next"] == {"after_date": last["date"], "after_id": last["id"]}

  async def test_filters_by_unmatched_true(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    open_row = await tx(session, company, user)
    await tx(session, company, user, journal_entry_id=uuid4())
    res = await client.get("/transactions?unmatched=true")
    assert [r["id"] for r in res.json()["data"]] == [str(open_row)]

  @AT_PIN
  async def test_answers_unmatched_true_with_what_open_bank_rows_answers_with_no_embed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Bulk-book and the 1:N split (#1553) anchor a row through transaction_voucher_links alone.
    open_row = await tx(session, company, user, tx_date=date(2026, 3, 2))
    split = await tx(session, company, user, tx_date=date(2026, 3, 1))
    await link(session, company, user, split, await posted_entry(session, company, user))
    await tx(session, company, user, is_ignored=True)
    await tx(session, company, user, is_business=False)
    res = await client.get("/transactions?unmatched=true")
    assert res.status_code == 200
    assert [r["id"] for r in res.json()["data"]] == [str(open_row)]
    assert res.json()["has_more"] is False
    assert "transaction_voucher_links" not in res.json()["data"][0]

  @AT_PIN
  async def test_answers_what_the_matcher_pointed_an_open_row_at_and_only_for_the_open_rows(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    pointed = uuid4()
    await tx(session, company, user, potential_invoice_id=pointed)
    [open_row] = (await client.get("/transactions?unmatched=true")).json()["data"]
    pointers = {"is_business", "potential_invoice_id", "potential_supplier_invoice_id", "potential_rot_rut_payout_request_id", "potential_journal_entry_id"}
    assert pointers <= open_row.keys()
    assert open_row["potential_invoice_id"] == str(pointed)
    [listed] = (await client.get("/transactions")).json()["data"]
    assert "potential_invoice_id" not in listed

  async def test_reads_ignored_rows_off_the_table_with_the_embed(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # unmatched=true&only_ignored=true is no open list.
    await tx(session, company, user)
    ignored = await tx(session, company, user, is_ignored=True)
    [row] = (await client.get("/transactions?unmatched=true&only_ignored=true")).json()["data"]
    assert (row["id"], row["transaction_voucher_links"]) == (str(ignored), [])

  async def test_embeds_transaction_voucher_links_in_every_mode_but_the_open_list_so_a_split_row_can_be_told_from_an_unbooked_one(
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

  @AT_PIN
  async def test_searches_description_and_merchant_across_every_row_when_q_is_given(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    by_title = await tx(session, company, user, description="Betalning ACME AB", tx_date=date(2026, 3, 2))
    by_merchant = await tx(session, company, user, merchant_name="Acme", tx_date=date(2026, 3, 1))
    await tx(session, company, user, description="Hyra")
    rows = (await client.get("/transactions?unmatched=true&q=Acme")).json()["data"]
    assert [r["id"] for r in rows] == [str(by_title), str(by_merchant)]
    assert rows[1]["merchant_name"] == "Acme"

  async def test_ignores_a_q_shorter_than_two_characters(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await tx(session, company, user, description="Hyra")
    assert len((await client.get("/transactions?unmatched=true&q=X")).json()["data"]) == 1

  @AT_PIN
  async def test_strips_the_filter_characters_from_q_so_a_term_cannot_add_a_clause(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    kept = await tx(session, company, user, description="Acme company_id.neq.x")
    await tx(session, company, user, description="Hyra")
    rows = (await client.get("/transactions", params={"unmatched": "true", "q": "Acme,company_id.neq.x(%)"})).json()["data"]
    assert [r["id"] for r in rows] == [str(kept)]

  @AT_PIN
  async def test_orders_newest_first_then_by_id_so_every_page_continues_where_the_one_before_ended(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    for n in (3, 1, 2):
      await tx(session, company, user, id=row_id(n), tx_date=date(2026, 3, 1))
    await tx(session, company, user, id=row_id(9), tx_date=date(2026, 3, 2))
    body = (await client.get("/transactions?unmatched=true")).json()
    assert [r["id"] for r in body["data"]] == [str(row_id(n)) for n in (9, 1, 2, 3)]
    assert body["next"] is None

  @AT_PIN
  async def test_reads_the_page_after_the_row_after_date_and_after_id_name(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    for n, day in ((1, 30), (2, 29), (3, 29), (4, 29), (5, 28)):
      await tx(session, company, user, id=row_id(n), tx_date=date(2026, 10, day))
    res = await client.get("/transactions", params={"unmatched": "true", "after_date": "2026-10-29", "after_id": str(row_id(3))})
    assert res.status_code == 200
    body = res.json()
    assert [r["id"] for r in body["data"]] == [str(row_id(4)), str(row_id(5))]
    assert (body["has_more"], body["next"]) == (False, None)

  @AT_PIN
  async def test_takes_back_its_own_next_the_cursor_of_the_last_row_it_answered(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await session.execute(
      text("""
        INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency)
        SELECT CAST('00000000-0000-4000-8000-' || lpad(to_hex(i), 12, '0') AS uuid), :u, :c, DATE '2026-10-29', 'Rad ' || i, i + 1, 'SEK'
        FROM generate_series(0, 500) AS i
      """),
      {"u": user.id, "c": company},
    )
    first = (await client.get("/transactions?unmatched=true")).json()
    assert first["next"] == {"after_date": "2026-10-29", "after_id": str(row_id(499))}
    second = await client.get("/transactions", params={"unmatched": "true", **first["next"]})
    assert second.status_code == 200
    assert [r["id"] for r in second.json()["data"]] == [str(row_id(500))]

  @AT_PIN
  async def test_keeps_the_account_scope_and_the_search_when_it_pages_each_is_its_own_filter(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    primary = await insert_cash_account(session, company, is_primary=True)
    other = await insert_cash_account(session, company, ledger_account="1940")
    day = date(2026, 10, 29)
    await tx(session, company, user, id=row_id(1), tx_date=day, description="Acme", cash_account_id=primary)  # before the cursor
    await tx(session, company, user, id=row_id(3), tx_date=day, description="Acme", cash_account_id=primary)
    await tx(session, company, user, id=row_id(4), tx_date=day, description="Acme")
    await tx(session, company, user, id=row_id(5), tx_date=day, description="Acme", cash_account_id=other)
    await tx(session, company, user, id=row_id(6), tx_date=day, description="Hyra", cash_account_id=primary)
    res = await client.get(
      "/transactions", params={"unmatched": "true", "account_number": "1930", "q": "Acme", "after_date": "2026-10-29", "after_id": str(row_id(2))}
    )
    assert res.status_code == 200
    assert [r["id"] for r in res.json()["data"]] == [str(row_id(3)), str(row_id(4))]

  @AT_PIN
  @pytest.mark.parametrize(
    "cursor",
    [
      {"after_date": "2026-10-29"},
      {"after_id": "00000000-0000-4000-8000-0000000001f3"},
      {"after_date": "2026-02-31", "after_id": "00000000-0000-4000-8000-0000000001f3"},
      {"after_date": "2026-10-29", "after_id": "x),company_id.neq.(y"},
    ],
  )
  async def test_refuses_a_half_cursor_an_impossible_date_or_an_id_that_is_not_a_uuid(
    self, client: httpx.AsyncClient, company: UUID, cursor: dict[str, str]
  ) -> None:
    res = await client.get("/transactions", params={"unmatched": "true", **cursor})
    assert res.status_code == 400
    assert res.json() == {"error": "Ogiltig fortsättning: after_date (ÅÅÅÅ-MM-DD) och after_id anges tillsammans"}

  @AT_PIN
  async def test_filters_by_reconciled_true(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await tx(session, company, user)
    entry = await posted_entry(session, company, user)
    booked = await tx(session, company, user, journal_entry_id=entry, tx_date=date(2026, 3, 2))
    # A row booked through a link has no pointer: the filter is never on it.
    split = await tx(session, company, user, tx_date=date(2026, 3, 1))
    await link(session, company, user, split, entry)
    # No is_ignored filter rides along in reconciled mode: an ignored booked row would still list (none exists).
    res = await client.get("/transactions?reconciled=true")
    assert [r["id"] for r in res.json()["data"]] == [str(booked), str(split)]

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


BODY = {"date": "2026-10-01", "description": "Kontantköp", "amount": -120, "currency": "SEK"}


async def created(client: httpx.AsyncClient, session: AsyncSession, **changes: Any) -> dict[str, Any]:
  res = await client.post("/transactions", json={**BODY, **changes})
  assert res.status_code == 201, res.text
  return await fetch_row(session, "transactions", UUID(res.json()["data"]["id"]))


async def row_count(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM transactions WHERE company_id = :c"), {"c": company})).scalar_one()


class TestCreateTransaction:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/transactions", json=BODY)).status_code == 401
    assert await row_count(session, company) == 0

  async def test_returns_400_on_an_invalid_payload_and_writes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.post("/transactions", json={**BODY, "amount": 0})).status_code == 400
    assert await row_count(session, company) == 0

  # crm#1171: the manual form stored every row with cash_account_id NULL, so it fell outside per-account reconciliation. It
  # now takes the default account in its currency, the rule the MCP and ingest doors use.
  @AT_PIN
  async def test_binds_the_row_to_the_only_enabled_account_in_its_currency(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    bank = await insert_cash_account(session, company, ledger_account="1920")
    await insert_cash_account(session, company, ledger_account="1940", enabled=False)
    await insert_cash_account(session, company, ledger_account="1950", currency="EUR")
    # A company card never takes a row created without an account.
    await insert_cash_account(session, company, ledger_account="2890", kind="card")
    row = await created(client, session)
    assert (row["company_id"], row["user_id"], row["cash_account_id"], row["amount"]) == (company, user.id, bank, -120)

  @AT_PIN
  async def test_binds_the_primary_when_several_accounts_share_the_currency(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, ledger_account="1940")
    primary = await insert_cash_account(session, company, is_primary=True)
    assert (await created(client, session))["cash_account_id"] == primary

  async def test_stores_the_row_unbound_when_no_single_account_answers_as_before(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, ledger_account="1940", currency="EUR")
    await insert_cash_account(session, company, ledger_account="1950", currency="EUR")
    row = await created(client, session, currency="EUR")
    assert (row["cash_account_id"], row["currency"]) == (None, "EUR")

  # Fortknox's own: one round trip pins the insert and its defaults.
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
