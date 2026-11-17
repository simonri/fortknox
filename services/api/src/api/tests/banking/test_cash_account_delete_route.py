"""Port of src/app/api/cash-accounts/[id]/__tests__/delete-route.test.ts (10): DELETE /cash-accounts/{id}, remove a
bank account that never became bookkeeping (#3130).

The TS queued remove_cash_account's jsonb answer on a mock. Here the RPC is ported
(api.cash_accounts.manage.remove_cash_account_rpc) and runs against the database: each refusal is the state that
makes the RPC refuse, the removal asserts what is gone and the audit row the RPC writes (its actor is the session
user), the busy code is a row that survives the delete, and the database's own owner/admin check is reached by
letting the operation's role check pass for a member.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent import service as agent_service
from api.cash_accounts import manage
from api.models.user import User
from api.tests.banking.conftest import cash_account, insert_bank_connection, insert_cash_account, insert_transaction, set_role
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CA_1931 = UUID("33333333-3333-4333-8333-333333333333")


def delete(client: httpx.AsyncClient, query: str = "", account_id: Any = CA_1931) -> Any:
  return client.delete(f"/cash-accounts/{account_id}{query}")


async def seed(session: AsyncSession, company: UUID, **overrides: Any) -> UUID:
  await insert_cash_account(session, company, ledger_account="1930", is_primary=True)
  return await insert_cash_account(session, company, id=CA_1931, **{"ledger_account": "1931", "name": "Privatkonto", **overrides})


async def tx_count(session: AsyncSession, cash_account_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM transactions WHERE cash_account_id = :ca"), {"ca": cash_account_id})).scalar_one()


async def test_returns_401_when_not_authenticated(app: FastAPI, session: AsyncSession, company: UUID) -> None:
  await seed(session, company)
  assert (await anonymous(app, "DELETE", f"/cash-accounts/{CA_1931}")).status_code == 401
  assert await cash_account(session, CA_1931) is not None


async def test_returns_403_for_a_member_without_calling_the_rpc(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company)
  await set_role(session, company, user.id, "member")
  called: list[Any] = []
  monkeypatch.setattr(manage, "remove_cash_account_rpc", lambda *a: called.append(a))
  res = await delete(client)
  assert res.status_code == 403
  assert res.json()["error"]["code"] == "FORBIDDEN"
  assert called == []


async def test_returns_400_on_an_unknown_query_parameter_or_a_dry_run_that_is_not_true_false(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company)
  called: list[Any] = []
  monkeypatch.setattr(manage, "remove_cash_account_rpc", lambda *a: called.append(a))
  assert (await delete(client, "?dry_run=yes")).status_code == 400
  assert (await delete(client, "?force=true")).status_code == 400
  assert called == []


async def test_returns_404_for_a_non_uuid_id_without_calling_the_rpc(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  called: list[Any] = []
  monkeypatch.setattr(manage, "remove_cash_account_rpc", lambda *a: called.append(a))
  res = await delete(client, account_id="not-a-uuid")
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "CASH_ACCOUNT_NOT_FOUND"
  assert called == []


async def test_returns_404_when_the_rpc_finds_no_such_account_in_the_company_another_companys_id_included(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  from api.tests.tenancy.conftest import make_company

  other = await make_company(session, user, name="Other AB", active=False)
  await insert_cash_account(session, other, id=CA_1931, ledger_account="1931")
  res = await delete(client)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "CASH_ACCOUNT_NOT_FOUND"
  assert await cash_account(session, CA_1931) is not None


async def _booked(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  await seed(session, company)
  period = await insert_period(session, company, user.id)
  entry, _ = await insert_entry(session, company, user.id, period, [("1931", 100, 0), ("3001", 0, 100)])
  await insert_transaction(session, company, user.id, cash_account_id=CA_1931, amount=100, journal_entry_id=entry)
  return {"transactions": 1}


async def _ignored(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  await seed(session, company)
  for _ in range(2):
    await insert_transaction(session, company, user.id, cash_account_id=CA_1931, is_ignored=True)
  return {"transactions": 2}


async def _match_history(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  await seed(session, company)
  tx = await insert_transaction(session, company, user.id, cash_account_id=CA_1931)
  await session.execute(text("INSERT INTO payment_match_log (user_id, transaction_id, action) VALUES (:u, :t, 'unmatched')"), {"u": user.id, "t": tx})
  return {"transactions": 1}


async def _in_use(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  await seed(session, company)
  await session.execute(
    text("INSERT INTO invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, 'SEK', :ca)"), {"c": company, "ca": CA_1931}
  )
  return {"dependencies": ["invoice-default"]}


async def _ledger_history(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  await seed(session, company)
  period = await insert_period(session, company, user.id)
  await insert_entry(session, company, user.id, period, [("1931", 100, 0), ("3001", 0, 100)])
  return {"ledger_account": "1931"}


async def _bank_connected(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  connection = await insert_bank_connection(session, company, user.id)
  await seed(session, company, bank_connection_id=connection, source="enable_banking")
  return {}


async def _primary(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  await insert_cash_account(session, company, id=CA_1931, ledger_account="1931", is_primary=True)
  return {}


@pytest.mark.parametrize(
  ("reason", "code", "arrange"),
  [
    ("bank_connected", "CASH_ACCOUNT_REMOVE_BANK_CONNECTED", _bank_connected),
    ("primary", "CASH_ACCOUNT_REMOVE_PRIMARY", _primary),
    ("booked", "CASH_ACCOUNT_REMOVE_BOOKED", _booked),
    ("ignored", "CASH_ACCOUNT_REMOVE_IGNORED", _ignored),
    ("match_history", "CASH_ACCOUNT_REMOVE_MATCH_HISTORY", _match_history),
    ("in_use", "CASH_ACCOUNT_REMOVE_IN_USE", _in_use),
    ("ledger_history", "CASH_ACCOUNT_REMOVE_LEDGER_HISTORY", _ledger_history),
  ],
)
async def test_maps_the_refusal_to_409_with_a_swedish_message_and_the_details(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, reason: str, code: str, arrange: Any
) -> None:
  extra = await arrange(session, company, user)
  res = await delete(client)
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == code
  assert any(word in error["message"] for word in ("kontot", "Kontot", "bankkonto"))
  assert error["details"] == {**error["details"], "cash_account_id": str(CA_1931), "reason": reason, **extra}
  assert await cash_account(session, CA_1931) is not None


async def test_removes_the_account_and_answers_what_went_the_actor_is_the_session_user(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company)
  receipt_tx = await insert_transaction(session, company, user.id, cash_account_id=CA_1931)
  for _ in range(2):
    await insert_transaction(session, company, user.id, cash_account_id=CA_1931)
  receipt = uuid4()
  await session.execute(
    text("INSERT INTO receipts (id, user_id, company_id, image_url, matched_transaction_id) VALUES (:id, :u, :c, 'r.jpg', :t)"),
    {"id": receipt, "u": user.id, "c": company, "t": receipt_tx},
  )
  res = await delete(client)
  assert res.status_code == 200
  assert res.json()["data"] == {
    "cash_account_id": str(CA_1931),
    "ledger_account": "1931",
    "deleted_transactions": 3,
    "released_underlag": 1,
    "released_obligations": 0,
  }
  assert await cash_account(session, CA_1931) is None
  assert await tx_count(session, CA_1931) == 0
  # The underlag stays, paired with nothing.
  assert (await session.execute(text("SELECT matched_transaction_id FROM receipts WHERE id = :id"), {"id": receipt})).scalar_one() is None
  audit = (
    (
      await session.execute(
        text("""
          SELECT actor_id, new_state FROM audit_log
          WHERE table_name = 'cash_accounts' AND record_id = :id AND action = 'DELETE' AND description LIKE 'Bank account removed%'
        """),
        {"id": CA_1931},
      )
    )
    .mappings()
    .one()
  )
  assert audit["actor_id"] == user.id
  assert audit["new_state"]["deleted_transactions"] == 3


async def test_dry_run_true_previews_the_rows_that_would_go_and_writes_nothing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company)
  for _ in range(2):
    await insert_transaction(session, company, user.id, cash_account_id=CA_1931, tx_date=date(2026, 4, 1))
  res = await delete(client, "?dry_run=true")
  assert res.status_code == 200
  assert res.json()["data"] == {"cash_account_id": str(CA_1931), "ledger_account": "1931", "transactions": 2, "underlag": 0}
  assert await cash_account(session, CA_1931) is not None
  assert await tx_count(session, CA_1931) == 2


async def test_a_concurrent_cash_account_change_answers_the_retryable_busy_code(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company)
  await insert_transaction(session, company, user.id, cash_account_id=CA_1931)
  # A row that survives the delete: what a concurrent writer slipping past the locks would leave.
  await session.execute(text("CREATE FUNCTION keep_one_tx() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"))
  await session.execute(text("CREATE TRIGGER keep_one_tx BEFORE DELETE ON transactions FOR EACH ROW EXECUTE FUNCTION keep_one_tx()"))
  res = await delete(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "CASH_ACCOUNT_OPERATION_BUSY"
  # All or nothing: the account is still there.
  assert await cash_account(session, CA_1931) is not None


async def test_the_databases_own_owner_admin_check_answers_403(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company)
  await set_role(session, company, user.id, "member")

  async def stale_admin(*args: Any) -> None:
    return None

  monkeypatch.setattr(agent_service, "require_company_admin", stale_admin)
  res = await delete(client)
  assert res.status_code == 403
  assert res.json()["error"]["code"] == "FORBIDDEN"
  assert await cash_account(session, CA_1931) is not None
