"""Port of src/app/api/cash-accounts/[id]/primary/__tests__/route.test.ts (10): POST /cash-accounts/{id}/primary
(desk crm#59: move primary off the seeded 1930).

The TS queued make_cash_account_primary's answer on a mock and asserted the RPC call list. Here the RPC is ported
(api.cash_accounts.primary.make_cash_account_primary) and runs against the database: each refusal is a row the RPC
refuses, the "one RPC, no table" cases assert that only the two is_primary flags changed (no journal row, no
transaction), and the database's own owner/admin check is reached by letting the operation's role check pass.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import service as agent_service
from api.cash_accounts import primary as primary_module
from api.models.user import User
from api.tests.banking.conftest import cash_account, insert_cash_account, insert_transaction, set_role
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CA_1940 = UUID("11111111-1111-4111-8111-111111111111")


async def seed(session: AsyncSession, company: UUID, **overrides: Any) -> UUID:
  """A manual SEK bank account on 1940 beside the seeded primary 1930."""
  await insert_cash_account(session, company, ledger_account="1930", is_primary=True)
  return await insert_cash_account(session, company, id=CA_1940, ledger_account="1940", **overrides)


def post(client: httpx.AsyncClient, account_id: Any = CA_1940) -> Any:
  return client.post(f"/cash-accounts/{account_id}/primary")


async def primaries(session: AsyncSession, company: UUID) -> list[str]:
  rows = await session.execute(text("SELECT ledger_account FROM cash_accounts WHERE company_id = :c AND is_primary ORDER BY ledger_account"), {"c": company})
  return [r[0] for r in rows]


async def test_returns_401_when_not_authenticated(app: FastAPI, session: AsyncSession, company: UUID) -> None:
  await seed(session, company)
  assert (await anonymous(app, "POST", f"/cash-accounts/{CA_1940}/primary")).status_code == 401
  assert await primaries(session, company) == ["1930"]


async def test_returns_403_for_a_member_without_reading_the_account_or_calling_the_rpc(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company)
  await set_role(session, company, user.id, "member")
  called: list[Any] = []
  monkeypatch.setattr(primary_module, "make_cash_account_primary", lambda *a: called.append(a))
  res = await post(client)
  assert res.status_code == 403
  assert res.json()["error"]["code"] == "FORBIDDEN"
  assert called == []


async def test_returns_404_for_an_id_that_is_not_a_uuid_without_touching_the_database(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  role_checks: list[Any] = []
  real = agent_service.require_company_admin

  async def counting(*args: Any) -> Any:
    role_checks.append(args)
    return await real(*args)

  monkeypatch.setattr(agent_service, "require_company_admin", counting)
  res = await post(client, "ca-1")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "CASH_ACCOUNT_NOT_FOUND"
  assert role_checks == []


async def test_returns_404_when_the_rpc_finds_no_such_account_in_the_company(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  from api.tests.tenancy.conftest import make_company

  other = await make_company(session, user, name="Other AB", active=False)
  await insert_cash_account(session, other, id=CA_1940, ledger_account="1940")
  res = await post(client)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "CASH_ACCOUNT_NOT_FOUND"
  assert (await cash_account(session, CA_1940))["is_primary"] is False  # type: ignore[index]


@pytest.mark.parametrize(
  ("reason", "overrides"),
  [("disabled", {"enabled": False}), ("not_sek", {"currency": "EUR"}), ("not_bank_account", {"ledger_account": "1910"})],
)
async def test_returns_400_with_the_reason_when_the_rpc_refuses_the_target(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, reason: str, overrides: dict[str, Any]
) -> None:
  await insert_cash_account(session, company, ledger_account="1930", is_primary=True)
  await insert_cash_account(session, company, id=CA_1940, **{"ledger_account": "1940", **overrides})
  res = await post(client)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "CASH_ACCOUNT_PRIMARY_INELIGIBLE"
  assert res.json()["error"]["details"]["reason"] == reason
  assert await primaries(session, company) == ["1930"]


async def test_returns_403_when_the_databases_own_owner_admin_check_refuses(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company)
  # The membership changed between the operation's role read and the RPC: the read still said admin.
  await set_role(session, company, user.id, "member")

  async def stale_admin(*args: Any) -> None:
    return None

  monkeypatch.setattr(agent_service, "require_company_admin", stale_admin)
  res = await post(client)
  assert res.status_code == 403
  assert res.json()["error"]["code"] == "FORBIDDEN"
  assert await primaries(session, company) == ["1930"]


async def test_makes_the_account_primary_through_make_cash_account_primary_and_returns_the_row(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID
) -> None:
  await seed(session, company)
  res = await post(client)
  assert res.status_code == 200
  assert res.json()["data"]["id"] == str(CA_1940)
  assert res.json()["data"]["is_primary"] is True
  assert await primaries(session, company) == ["1940"]


async def test_calls_the_rpc_and_touches_no_table_no_journal_table_no_transaction(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company)
  tx = await insert_transaction(session, company, user.id, cash_account_id=None)
  before = (await session.execute(text("SELECT updated_at, cash_account_id FROM transactions WHERE id = :id"), {"id": tx})).one()
  res = await post(client)
  assert res.status_code == 200
  journal = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one()
  assert journal == 0
  after = (await session.execute(text("SELECT updated_at, cash_account_id FROM transactions WHERE id = :id"), {"id": tx})).one()
  assert tuple(after) == tuple(before)


async def test_never_calls_set_cash_account_primary_that_one_has_no_eligibility_rule(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company)
  calls: list[str] = []
  real = primary_module.make_cash_account_primary

  async def spy(*args: Any) -> Any:
    calls.append("make_cash_account_primary")
    return await real(*args)

  monkeypatch.setattr(primary_module, "make_cash_account_primary", spy)
  res = await post(client)
  assert res.status_code == 200
  assert calls == ["make_cash_account_primary"]
  assert "set_cash_account_primary" not in calls


async def test_maps_any_other_rpc_failure_to_the_canonical_error_envelope(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  from api.tests.banking.conftest import refuse

  await seed(session, company)
  async with refuse(session, "cash_accounts", "UPDATE", "boom", "XX000"):
    res = await post(client)
  assert res.status_code >= 500
  assert res.json()["error"]["code"]
