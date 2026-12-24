"""Port of src/app/api/cash-accounts/ledger-suggestions/__tests__/route.test.ts (6): GET /cash-accounts/ledger-suggestions
(crm#1066). The TS queued the two RPCs' answers; here both run against real bank rows and verifikat: one bank account on
1940 whose unbooked transactions are booked on 1920."""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.cash_accounts import ledger_suggestions
from api.models.user import User
from api.tests.banking.bank_feed_fakes import CONNECTION, AsyncSpy
from api.tests.banking.conftest import insert_cash_account, insert_transaction
from api.tests.ledger.conftest import anonymous, insert_account, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/cash-accounts/ledger-suggestions"
IBAN = "SE0000000000000000004417"
HITS = 6


async def seed(session: AsyncSession, company: UUID, user: User, *, booked_on: str = "1920", connection_id: str = CONNECTION) -> UUID:
  """`HITS` unbooked rows with a verifikat each on `booked_on`, and one row already booked on 1940."""
  await session.execute(
    text("INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, accounts_data) VALUES (:id, :u, :c, 'Testbanken', 'active', :a)"),
    {"id": UUID(connection_id), "u": user.id, "c": company, "a": json.dumps([{"uid": "uid-a", "iban": IBAN, "currency": "SEK", "enabled": True}])},
  )
  account = await insert_cash_account(
    session, company, ledger_account="1940", bank_connection_id=UUID(connection_id), external_uid="uid-a", iban=IBAN, name="Företagskonto"
  )
  period = await insert_period(session, company, user.id)
  for i in range(HITS):
    day = date(2026, 3, 1 + i)
    await insert_entry(session, company, user.id, period, [(booked_on, 100 + i, 0), ("3001", 0, 100 + i)], entry_date=day)
    await insert_transaction(session, company, user.id, cash_account_id=account, amount=100 + i, date=day)
  own, _ = await insert_entry(session, company, user.id, period, [("6991", 50, 0), ("1940", 0, 50)], entry_date=date(2026, 4, 1))
  await insert_transaction(session, company, user.id, cash_account_id=account, amount=-50, date=date(2026, 4, 1), journal_entry_id=own)
  return account


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  load = AsyncSpy()
  monkeypatch.setattr(ledger_suggestions, "load_ledger_suggestions", load)
  assert (await anonymous(app, "GET", URL)).status_code == 401
  assert load.calls == []


async def test_returns_400_for_a_connection_id_that_is_not_a_uuid_and_for_an_unknown_parameter(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  load = AsyncSpy()
  monkeypatch.setattr(ledger_suggestions, "load_ledger_suggestions", load)
  for query in ("?connection_id=not-a-uuid", "?company_id=company-2"):
    assert (await client.get(f"{URL}{query}")).status_code == 400
  assert load.calls == []


async def test_returns_404_for_a_bank_connection_the_company_does_not_have(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  elsewhere = str(uuid4())
  await seed(session, await make_company(session, user, name="Annat AB", active=False), user, connection_id=elsewhere)
  evidence = AsyncSpy([])
  monkeypatch.setattr(ledger_suggestions, "cash_account_ledger_evidence", evidence)
  res = await client.get(f"{URL}?connection_id={elsewhere}")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "NOT_FOUND"
  # No ledger read for a connection that is not there.
  assert evidence.calls == []


async def test_returns_an_empty_list_when_the_books_agree_with_the_mapping(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user, booked_on="1940")
  res = await client.get(URL)
  assert res.status_code == 200
  assert res.json()["data"]["suggestions"] == []


async def test_returns_the_suggestion_with_the_bank_picker_request_that_makes_the_change(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  account = await seed(session, company, user)
  await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number IN ('1920', '1940')"), {"c": company})
  await insert_account(session, company, user.id, "1920", account_name="PlusGiro")
  res = await client.get(f"{URL}?connection_id={CONNECTION}")
  assert res.status_code == 200
  expected: list[dict[str, Any]] = [
    {
      "id": f"move:{account}>1920",
      "kind": "move",
      "accounts": [
        {
          "cash_account_id": str(account),
          "connection_id": CONNECTION,
          "uid": "uid-a",
          "label": "••4417",
          "from_ledger": "1940",
          "from_ledger_name": None,
          "to_ledger": "1920",
          "to_ledger_name": "PlusGiro",
          "basis": "transactions",
          "hits": HITS,
          "balance_date": None,
          "booked_rows": 1,
        }
      ],
      "selection": {"connection_id": CONNECTION, "enabled_uids": ["uid-a"], "account_mappings": [{"uid": "uid-a", "ledger_account": "1920"}]},
      "one_click": True,
      "two_connections": False,
    }
  ]
  assert res.json()["data"]["suggestions"] == expected


async def test_answers_a_failed_ledger_read_with_the_error_envelope_not_an_empty_list(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  monkeypatch.setattr(ledger_suggestions, "_LEDGER_EVIDENCE", text("SELECT 1 / 0"))
  res = await client.get(URL)
  assert res.status_code >= 500
  assert isinstance(res.json()["error"]["code"], str)
  assert "data" not in res.json()
