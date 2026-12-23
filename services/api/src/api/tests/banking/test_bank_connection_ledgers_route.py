"""Port of src/app/api/bank/connections/[id]/ledgers/__tests__/route.test.ts (13): PATCH /bank/connections/{id}/ledgers,
change a bank account's ledger account on any connection (crm#1395). change_bank_account_ledgers is a stub, faked as the
TS mocked it."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.cash_accounts import ledger_change
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.tests.banking.bank_feed_fakes import CONNECTION, AsyncSpy, ctx_ids, ok, refused
from api.tests.banking.conftest import set_role
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = f"/bank/connections/{CONNECTION}/ledgers"
BODY = {"accounts": [{"uid": "uid-pg", "ledger_account": "1920"}]}
MOVE = {
  "uid": "uid-pg",
  "name": "Plusgirokonto",
  "iban_last4": "4308",
  "currency": "SEK",
  "cash_account_id": "cash-1",
  "from_ledger": "1931",
  "to_ledger": "1920",
  "booked_rows": 0,
  "unbooked_rows": 41,
  "swapped": False,
}


@pytest.fixture(autouse=True)
def change(monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
  spy = AsyncSpy(ok({"connection_id": CONNECTION, "moves": [MOVE]}))
  monkeypatch.setattr(ledger_change, "change_bank_account_ledgers", spy)
  return spy


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID, change: AsyncSpy) -> None:
  assert (await anonymous(app, "PATCH", URL, json=BODY)).status_code == 401
  assert change.calls == []


async def test_returns_403_for_a_viewer(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, change: AsyncSpy) -> None:
  await set_role(session, company, user.id, "viewer")
  assert (await client.patch(URL, json=BODY)).status_code == 403
  assert change.calls == []


@pytest.mark.parametrize(
  "body",
  [
    pytest.param({"accounts": []}, id="no accounts"),
    pytest.param({"accounts": [{"uid": "uid-pg", "ledger_account": "19x0"}]}, id="a ledger account that is not an account number"),
    pytest.param({"accounts": [{"uid": "uid-pg", "ledger_account": 1920}]}, id="an account number as a number"),
    pytest.param({"accounts": [{"uid": "uid-pg", "ledger_account": "1920", "enabled": True}]}, id="an unknown field"),
  ],
)
async def test_returns_400_for_a_malformed_body(client: httpx.AsyncClient, company: UUID, change: AsyncSpy, body: Any) -> None:
  assert (await client.patch(URL, json=body)).status_code == 400
  assert change.calls == []


async def test_answers_400_when_the_service_refuses_a_ledger_account_outside_the_bank_accounts(
  client: httpx.AsyncClient, company: UUID, change: AsyncSpy
) -> None:
  change.answer = refused("VALIDATION_ERROR", details={"field": "ledger_account", "reason": "not_a_bank_account"})
  assert (await client.patch(URL, json={"accounts": [{"uid": "uid-pg", "ledger_account": "3001"}]})).status_code == 400
  assert len(change.calls) == 1


async def test_returns_400_on_a_dry_run_that_is_not_true_false(client: httpx.AsyncClient, company: UUID, change: AsyncSpy) -> None:
  assert (await client.patch(f"{URL}?dry_run=yes", json=BODY)).status_code == 400
  assert change.calls == []


async def test_returns_404_for_a_non_uuid_connection_id_without_calling_the_service(client: httpx.AsyncClient, company: UUID, change: AsyncSpy) -> None:
  res = await client.patch("/bank/connections/not-a-uuid/ledgers", json=BODY)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "NOT_FOUND"
  assert change.calls == []


async def test_returns_404_when_the_company_has_no_such_connection(client: httpx.AsyncClient, company: UUID, change: AsyncSpy) -> None:
  change.answer = refused("NOT_FOUND")
  assert (await client.patch(URL, json=BODY)).status_code == 404


async def test_answers_the_preview_on_a_dry_run(client: httpx.AsyncClient, company: UUID, user: User, change: AsyncSpy) -> None:
  change.answer = OperationOutcome(ok=True, dry_run=True, preview={"connection_id": CONNECTION, "moves": [MOVE]})
  res = await client.patch(f"{URL}?dry_run=true", json=BODY)
  assert res.status_code == 200
  assert res.json()["data"] == {"connection_id": CONNECTION, "moves": [MOVE]}
  [((ctx, connection_id, accounts), options)] = change.calls
  assert ctx_ids(ctx) == (company, user.id)
  assert (connection_id, accounts, options) == (CONNECTION, BODY["accounts"], {"dry_run": True})


async def test_changes_the_ledger_account_and_answers_the_moves(client: httpx.AsyncClient, company: UUID, change: AsyncSpy) -> None:
  res = await client.patch(URL, json=BODY)
  assert res.status_code == 200
  assert res.json()["data"]["moves"] == [MOVE]
  assert change.calls[0][1] == {"dry_run": False}


async def test_answers_a_refusal_in_the_canonical_envelope_with_its_swedish_sentence(client: httpx.AsyncClient, company: UUID, change: AsyncSpy) -> None:
  change.answer = refused("BANK_LEDGER_CHANGE_NOT_ACTIVE")
  res = await client.patch(URL, json=BODY)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "BANK_LEDGER_CHANGE_NOT_ACTIVE"
  assert "inte aktiv" in res.json()["error"]["message"]
