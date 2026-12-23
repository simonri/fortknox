"""Port of src/app/api/cash-accounts/[id]/archive/__tests__/route.test.ts (12): POST /cash-accounts/{id}/archive (PH 222).
A mistakenly connected account that removal must keep (its ledger holds the company's own history, or a row on it was
booked) is archived instead: turned off, every row kept. archive_cash_account_rpc is ported, so each refusal is the state
that makes it refuse."""

import re
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent import service as agent_service
from api.cash_accounts import manage
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.conftest import cash_account, insert_bank_connection, insert_cash_account, insert_transaction, set_role
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNT = UUID("22222222-2222-4222-8222-222222222222")


def archive(client: httpx.AsyncClient, query: str = "", account_id: Any = ACCOUNT) -> Any:
  return client.post(f"/cash-accounts/{account_id}/archive{query}")


async def seed(session: AsyncSession, company: UUID, user: User, *, history: bool = True, **columns: Any) -> None:
  """The account on 1930, with the company's own history on the ledger unless `history` is off, and two open rows."""
  await insert_cash_account(session, company, ledger_account="1940", is_primary=not columns.get("is_primary", False))
  await insert_cash_account(session, company, id=ACCOUNT, **{"ledger_account": "1930", "name": "Privatkonto", **columns})
  if history:
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("1930", 500, 0), ("2081", 0, 500)])
  for amount in (-100, 250):
    await insert_transaction(session, company, user.id, cash_account_id=ACCOUNT, amount=amount, date=date(2026, 3, 2))


async def is_enabled(session: AsyncSession) -> bool:
  row = await cash_account(session, ACCOUNT)
  assert row is not None
  return bool(row["enabled"])


async def test_returns_401_when_not_authenticated(app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  assert (await anonymous(app, "POST", f"/cash-accounts/{ACCOUNT}/archive")).status_code == 401
  assert await is_enabled(session)


async def test_returns_403_for_a_member_without_calling_the_rpc(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  await set_role(session, company, user.id, "member")
  rpc = AsyncSpy()
  monkeypatch.setattr(manage, "archive_cash_account_rpc", rpc)
  res = await archive(client)
  assert res.status_code == 403
  assert res.json()["error"]["code"] == "FORBIDDEN"
  assert rpc.calls == []


async def test_returns_400_on_an_unknown_query_parameter(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  rpc = AsyncSpy()
  monkeypatch.setattr(manage, "archive_cash_account_rpc", rpc)
  assert (await archive(client, "?dry_run=yes")).status_code == 400
  assert (await archive(client, "?force=true")).status_code == 400
  assert rpc.calls == []


async def test_returns_404_for_a_non_uuid_id_and_for_an_account_the_rpc_does_not_find(client: httpx.AsyncClient, company: UUID) -> None:
  for account_id in ("nope", uuid4()):
    res = await archive(client, account_id=account_id)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_NOT_FOUND"


@pytest.mark.parametrize(
  ("reason", "code", "message"),
  [
    ("primary", "CASH_ACCOUNT_REMOVE_PRIMARY", r"Gör primärt"),
    ("bank_connected", "CASH_ACCOUNT_REMOVE_BANK_CONNECTED", r"Koppla från"),
    ("invoice_payee", "CASH_ACCOUNT_ARCHIVE_INVOICE_PAYEE", r"fakturor"),
    ("removable", "CASH_ACCOUNT_ARCHIVE_REMOVABLE", r"Ta bort"),
    ("already_archived", "CASH_ACCOUNT_ARCHIVE_ALREADY", r"arkiverat"),
  ],
)
async def test_maps_a_refusal_to_409_with_the_way_out(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, reason: str, code: str, message: str
) -> None:
  columns: dict[str, Any] = {
    "primary": {"is_primary": True},
    "bank_connected": {},
    "invoice_payee": {"invoice_payee": True},
    "removable": {"history": False},
    "already_archived": {"enabled": False},
  }[reason]
  if reason == "bank_connected":
    columns = {"bank_connection_id": await insert_bank_connection(session, company, user.id)}
  await seed(session, company, user, **columns)
  before = await cash_account(session, ACCOUNT)
  res = await archive(client)
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == code
  assert re.search(message, error["message"])
  assert (error["details"]["cash_account_id"], error["details"]["reason"]) == (str(ACCOUNT), reason)
  assert await cash_account(session, ACCOUNT) == before


async def test_archives_the_account_and_answers_why_it_was_kept_the_actor_is_the_session_user(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company, user)
  res = await archive(client)
  assert res.status_code == 200
  assert res.json()["data"] == {"cash_account_id": str(ACCOUNT), "ledger_account": "1930", "kept_because": "ledger_history", "open_transactions": 2}
  assert not await is_enabled(session)
  actor = await session.execute(
    text("SELECT actor_id FROM audit_log WHERE table_name = 'cash_accounts' AND record_id = :id AND jsonb_exists(new_state, 'archived')"), {"id": ACCOUNT}
  )
  assert actor.scalar_one() == user.id


async def test_dry_run_previews_without_writing(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  res = await archive(client, "?dry_run=true")
  assert res.status_code == 200
  assert res.json()["data"]["kept_because"] == "ledger_history"
  assert res.json()["data"]["open_transactions"] == 2
  assert await is_enabled(session)


async def test_the_databases_own_owner_admin_check_answers_403(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  await set_role(session, company, user.id, "member")
  monkeypatch.setattr(agent_service, "require_company_admin", AsyncSpy(None))
  assert (await archive(client)).status_code == 403
  assert await is_enabled(session)
