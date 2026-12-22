"""Port of src/lib/bank-sync/__tests__/ingest-route.test.ts (5 cases, 8 rows): resolveBankIngestRoute over the
resolve_bank_ingest_route RPC (the TS's mocked `supabase.rpc`, here the replaced resolve_bank_ingest_route_rpc), and
isBankRouteUnresolved. Below them, the RPC itself (db_objects: banking, python_service) against real rows: each
refusal name, the md5 token Postgres computes over the route's configuration, and the FOR SHARE variant."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cash_accounts.manage import CashAccountRpcError
from api.models.user import User
from api.open_banking import ingest_route
from api.open_banking.ingest_route import is_bank_route_unresolved, is_bank_routing_conflict, resolve_bank_ingest_route, resolve_bank_ingest_route_rpc
from api.tests.banking.conftest import insert_cash_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROUTE = {
  "connectionId": "connection",
  "accountUid": "uid",
  "currency": "SEK",
  "sessionId": "session",
  "cashAccountId": "cash",
  "ledgerAccount": "1930",
  "token": "token",
}


class Rpc:
  """`vi.fn().mockResolvedValue({ data, error })`: answers `data`, or raises `error` as the RPC's refusal."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, data: Any = None, error: Exception | None = None) -> None:
    self.calls: list[dict[str, Any]] = []

    async def rpc(_session: Any, company_id: Any, connection_id: Any, account_uid: str, currency: str, lock: bool = False) -> Any:
      self.calls.append({"p_company_id": company_id, "p_connection_id": connection_id, "p_account_uid": account_uid, "p_currency": currency})
      if error is not None:
        raise error
      return data

    monkeypatch.setattr(ingest_route, "resolve_bank_ingest_route_rpc", rpc)


class TestResolveBankIngestRoute:
  async def test_requests_the_company_scoped_uid_route_and_returns_its_checked_context(self, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpc(monkeypatch, ROUTE)
    assert await resolve_bank_ingest_route(None, "company", "connection", "uid", "sek") == ROUTE  # type: ignore[arg-type]
    assert rpc.calls == [{"p_company_id": "company", "p_connection_id": "connection", "p_account_uid": "uid", "p_currency": "sek"}]

  @pytest.mark.parametrize(
    "data", [None, {**ROUTE, "token": None}, {**ROUTE, "accountUid": "different"}, {**ROUTE, "currency": "EUR"}], ids=["null", "no-token", "uid", "currency"]
  )
  async def test_rejects_missing_or_inconsistent_context(self, monkeypatch: pytest.MonkeyPatch, data: Any) -> None:
    Rpc(monkeypatch, data)
    with pytest.raises(Exception, match="could not be resolved"):
      await resolve_bank_ingest_route(None, "company", "connection", "uid", "SEK")  # type: ignore[arg-type]

  async def test_does_not_convert_a_database_error_into_an_unbound_destination(self, monkeypatch: pytest.MonkeyPatch) -> None:
    Rpc(monkeypatch, error=CashAccountRpcError("route changed", "40001"))
    with pytest.raises(Exception) as caught:
      await resolve_bank_ingest_route(None, "company", "connection", "uid", "SEK")  # type: ignore[arg-type]
    assert getattr(caught.value, "code", None) == "40001"

  async def test_keeps_a_pt409_refusal_name_verbatim_so_it_stays_dispatchable(self, monkeypatch: pytest.MonkeyPatch) -> None:
    Rpc(monkeypatch, error=CashAccountRpcError("BANK_INGEST_ROUTE_UNRESOLVED", "PT409"))
    with pytest.raises(Exception) as caught:
      await resolve_bank_ingest_route(None, "company", "connection", "uid", "SEK")  # type: ignore[arg-type]
    assert getattr(caught.value, "code", None) == "PT409"
    assert str(caught.value) == "BANK_INGEST_ROUTE_UNRESOLVED"
    assert is_bank_route_unresolved(caught.value) is True


class TestIsBankRouteUnresolved:
  async def test_matches_only_the_unresolved_route_not_other_routing_conflicts(self) -> None:
    other = CashAccountRpcError("BANK_INGEST_ACCOUNT_CHANGED", "PT409")
    assert is_bank_routing_conflict(other) is True
    assert is_bank_route_unresolved(other) is False
    assert is_bank_route_unresolved(CashAccountRpcError("BANK_INGEST_ROUTE_UNRESOLVED", "40001")) is False
    assert is_bank_route_unresolved(None) is False


# ── The RPC against real rows ──

IBAN = "SE4550000000058398257466"


async def _connection(session: AsyncSession, company: UUID, user: User, accounts: Any, **columns: Any) -> UUID:
  values: dict[str, Any] = {
    "id": uuid4(),
    "user_id": user.id,
    "company_id": company,
    "bank_name": "Testbanken",
    "status": "active",
    "session_id": "sess-1",
    "accounts_data": json.dumps(accounts),
    **columns,
  }
  cols = ", ".join(values)
  binds = ", ".join("CAST(:accounts_data AS jsonb)" if k == "accounts_data" else f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO bank_connections ({cols}) VALUES ({binds})"), values)
  return values["id"]


async def _bound(
  session: AsyncSession, company: UUID, user: User, *, entry: dict[str, Any] | None = None, cash: dict[str, Any] | None = None
) -> tuple[UUID, UUID]:
  account = {"uid": "acc-1", "currency": "SEK", "enabled": True, "ledger_account": "1930", "iban": "SE45 5000 0000 0583 9825 7466", **(entry or {})}
  connection = await _connection(session, company, user, [account])
  columns = {"external_uid": "acc-1", "bank_connection_id": connection, "source": "enable_banking", "iban": IBAN, **(cash or {})}
  cash_id = await insert_cash_account(session, company, ledger_account=columns.pop("ledger_account", "1930"), **columns)
  return connection, cash_id


async def _refusal(session: AsyncSession, company: UUID, connection: UUID, currency: str = "SEK", uid: str = "acc-1") -> str:
  with pytest.raises(CashAccountRpcError) as caught:
    await resolve_bank_ingest_route_rpc(session, company, connection, uid, currency)
  assert caught.value.code == "PT409"
  return str(caught.value)


class TestResolveBankIngestRouteRpc:
  async def test_answers_the_bound_route_with_postgres_token(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection, cash_id = await _bound(session, company, user)
    route = await resolve_bank_ingest_route_rpc(session, company, connection, "acc-1", "sek")
    expected = (
      await session.execute(
        text(
          """SELECT md5(jsonb_build_array('bank-route-v1', CAST(:c AS uuid), CAST(:conn AS uuid), 'sess-1', 'acc-1',
                    CAST(:cash AS uuid), '1930', 'SEK', CAST(:iban AS text), NULL::text, true, 'true')::text)"""
        ),
        {"c": str(company), "conn": str(connection), "cash": str(cash_id), "iban": IBAN},
      )
    ).scalar_one()
    assert route == {
      "connectionId": str(connection),
      "sessionId": "sess-1",
      "accountUid": "acc-1",
      "cashAccountId": str(cash_id),
      "ledgerAccount": "1930",
      "currency": "SEK",
      "aggregator": "enable_banking",
      "bic": None,
      "token": expected,
    }
    # The wrapper accepts it (lower-case currency in, upper-case route out) and the locked variant agrees.
    assert await resolve_bank_ingest_route(session, company, str(connection), "acc-1", "sek") == route
    assert await resolve_bank_ingest_route_rpc(session, company, connection, "acc-1", "SEK", lock=True) == route

  async def test_the_token_changes_with_the_configuration(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection, cash_id = await _bound(session, company, user)
    before = (await resolve_bank_ingest_route_rpc(session, company, connection, "acc-1", "SEK"))["token"]
    await session.execute(text("UPDATE cash_accounts SET bban = '50000000058398257466' WHERE id = :id"), {"id": cash_id})
    after = (await resolve_bank_ingest_route_rpc(session, company, connection, "acc-1", "SEK"))["token"]
    assert before != after

  @pytest.mark.parametrize(
    "columns",
    [{"status": "pending_selection"}, {"status": "revoked"}, {"session_id": None}],
    ids=["pending", "revoked", "no-session"],
  )
  async def test_refuses_a_connection_that_is_not_live(self, session: AsyncSession, company: UUID, user: User, columns: dict[str, Any]) -> None:
    connection = await _connection(session, company, user, [{"uid": "acc-1", "currency": "SEK"}], **columns)
    assert await _refusal(session, company, connection) == "BANK_INGEST_CONNECTION_CHANGED"

  async def test_refuses_another_companys_connection(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection, _ = await _bound(session, company, user)
    assert await _refusal(session, uuid4(), connection) == "BANK_INGEST_CONNECTION_CHANGED"

  @pytest.mark.parametrize(
    ("accounts", "currency"),
    [
      ([], "SEK"),
      ([{"uid": "acc-1", "currency": "SEK"}, {"uid": "acc-1", "currency": "SEK"}], "SEK"),
      ([{"uid": "acc-1", "currency": "SEK", "enabled": False}], "SEK"),
      ([{"uid": "acc-1", "currency": "EUR"}], "SEK"),
    ],
    ids=["missing", "duplicated", "disabled", "currency"],
  )
  async def test_refuses_an_account_entry_that_changed(self, session: AsyncSession, company: UUID, user: User, accounts: Any, currency: str) -> None:
    connection = await _connection(session, company, user, accounts)
    assert await _refusal(session, company, connection, currency) == "BANK_INGEST_ACCOUNT_CHANGED"

  @pytest.mark.parametrize(
    ("entry", "cash"),
    [
      ({}, {"enabled": False}),
      ({}, {"external_uid": "other"}),
      ({"ledger_account": "1931"}, {}),
      ({"ledger_account": None}, {}),
    ],
    ids=["disabled-cash", "unbound", "ledger-differs", "entry-without-ledger"],
  )
  async def test_refuses_an_unresolved_route(self, session: AsyncSession, company: UUID, user: User, entry: dict[str, Any], cash: dict[str, Any]) -> None:
    connection, _ = await _bound(session, company, user, entry=entry, cash=cash)
    assert await _refusal(session, company, connection) == "BANK_INGEST_ROUTE_UNRESOLVED"

  async def test_refuses_an_account_whose_iban_drifted(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection, _ = await _bound(session, company, user, entry={"iban": "SE99 1200 0000 0000 0000 0001"})
    assert await _refusal(session, company, connection) == "BANK_INGEST_IDENTITY_CHANGED"

  async def test_an_entry_without_an_iban_is_not_an_identity_change(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection, _ = await _bound(session, company, user, entry={"iban": "  "})
    assert (await resolve_bank_ingest_route_rpc(session, company, connection, "acc-1", "SEK"))["ledgerAccount"] == "1930"
