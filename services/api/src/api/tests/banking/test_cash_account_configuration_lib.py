"""Port of src/lib/cash-accounts/__tests__/configuration.test.ts (11 cases, 21 rows): the checked bank configuration
calls (readBankConfiguration, saveBankAccountSelection, readBankCallbackConfiguration, finalizeBankCallback;
api.cash_accounts.configuration, ported early by banking.api.01/.03).

The TS mocked `supabase.rpc`; here each RPC port (read_bank_configuration_rpc, save_bank_account_selection_rpc,
finalize_bank_callback_rpc) is replaced on the module, answering `data` or raising its refusal. The
read_bank_callback_configuration RPC's attempt check (this user's pending OAuth attempt, a writer of the company) is
SQL in the port, so those cases insert the pending attempt row; the snapshot it then reads is the replaced RPC. The
chart rows come from import_export's buildSIEAccountRows (a stub), faked with its TS behavior.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cash_accounts import configuration
from api.cash_accounts.configuration import finalize_bank_callback, read_bank_callback_configuration, read_bank_configuration, save_bank_account_selection
from api.cash_accounts.manage import CashAccountRpcError
from api.models.user import User
from api.sie import service as sie_service
from api.tests.banking.test_enable_banking_callback_e2e import build_sie_account_rows
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Rpc:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, data: Any = None, error: Exception | None = None) -> None:
    self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def recorder(name: str) -> Any:
      async def rpc(_session: Any, *args: Any) -> Any:
        self.calls.append((name, args))
        if error is not None:
          raise error
        return data

      return rpc

    monkeypatch.setattr(configuration, "read_bank_configuration_rpc", recorder("read_bank_configuration"))
    monkeypatch.setattr(configuration, "save_bank_account_selection_rpc", recorder("save_bank_account_selection"))
    monkeypatch.setattr(configuration, "finalize_bank_callback_rpc", recorder("finalize_bank_callback"))
    fake_if_stubbed(monkeypatch, sie_service, "build_sie_account_rows", build_sie_account_rows)


class TestCheckedBankConfigurationCalls:
  async def test_reads_the_company_scoped_snapshot(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    receipt = {"token": "token", "connection": {"id": "connection", "status": "active", "session_id": "session", "bank_name": "Bank", "accounts_data": []}}
    rpc = Rpc(monkeypatch, receipt)
    assert await read_bank_configuration(session, "company", "connection") == receipt
    assert rpc.calls == [("read_bank_configuration", ("company", "connection"))]

  async def test_creates_chart_metadata_and_saves_every_selection_through_one_checked_rpc(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    receipt = {"status": "active", "accounts": [{"uid": "a", "balance": 50}]}
    rpc = Rpc(monkeypatch, receipt)
    selections = [
      {"uid": "a", "currency": "SEK", "enabled": True, "ledger_account": "1930"},
      {"uid": "b", "currency": "EUR", "enabled": True, "ledger_account": "1932"},
      {"uid": "c", "currency": "SEK", "enabled": False},
    ]
    assert await save_bank_account_selection(session, "company", "user", "connection", "token", selections) == receipt
    assert len(rpc.calls) == 1
    name, (company, user, connection, token, sent, chart, initial_sync) = rpc.calls[0]
    assert (name, company, user, connection, token, sent) == ("save_bank_account_selection", "company", "user", "connection", "token", selections)
    assert [(c["account_number"], c["account_name"]) for c in chart] == [("1930", "Företagskonto"), ("1932", "Bankkonto EUR")]
    assert {k: chart[0][k] for k in ("company_id", "user_id", "account_type")} == {"company_id": "company", "user_id": "user", "account_type": "asset"}
    assert chart[1]["normal_balance"] == "debit"
    assert initial_sync is None

  @pytest.mark.parametrize("code", ["P0002", "PT409", "42501"])
  async def test_preserves_database_error_code(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    Rpc(monkeypatch, error=CashAccountRpcError("Database refusal", code))
    with pytest.raises(Exception) as read_error:
      await read_bank_configuration(session, "company", "connection")
    assert getattr(read_error.value, "code", None) == code
    with pytest.raises(Exception) as save_error:
      await save_bank_account_selection(session, "company", "user", "connection", "token", [])
    assert getattr(save_error.value, "code", None) == code

  async def test_carries_a_registered_refusal_name_as_the_code_and_keeps_unknown_names_on_the_sqlstate(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def save(error: CashAccountRpcError) -> Exception:
      Rpc(monkeypatch, error=error)
      with pytest.raises(Exception) as caught:
        await save_bank_account_selection(session, "company", "user", "connection", "token", [])
      return caught.value

    keeper = await save(CashAccountRpcError("CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT", "23514"))
    assert (getattr(keeper, "code", None), getattr(keeper, "pg_code", None)) == ("CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT", "23514")
    changed = await save(CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409"))
    assert (getattr(changed, "code", None), getattr(changed, "pg_code", None)) == ("BANK_CONFIGURATION_CHANGED", "PT409")
    unknown = await save(CashAccountRpcError("some_check_constraint", "23514"))
    assert getattr(unknown, "code", None) == "23514"

  async def test_refuses_absent_read_and_write_receipts(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    Rpc(monkeypatch, None)
    with pytest.raises(Exception, match="snapshot missing"):
      await read_bank_configuration(session, "company", "connection")
    with pytest.raises(Exception, match="receipt missing"):
      await save_bank_account_selection(session, "company", "user", "connection", "token", [])


async def pending_attempt(session: AsyncSession, company: UUID, user: User) -> str:
  """The initiating OAuth attempt read_bank_callback_configuration's own check looks for."""
  connection_id = uuid4()
  await session.execute(
    text("INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, oauth_state) VALUES (:id, :u, :c, 'Bank', 'pending', 'oauth')"),
    {"id": connection_id, "u": user.id, "c": company},
  )
  return str(connection_id)


def callback_input(company: str, user: str, connection: str) -> dict[str, Any]:
  return {
    "companyId": company,
    "userId": user,
    "connectionId": connection,
    "oauthState": "oauth",
    "expectedToken": "token",
    "sessionId": "new-session",
    "consentExpires": None,
    "noIbanPairs": {},
    "accounts": [{"uid": "a", "currency": "SEK", "enabled": True}, {"uid": "b", "currency": "EUR", "enabled": True}],
    "mirrors": [
      {"uid": "a", "ledger_account": "1930", "reuse_cash_account_id": None},
      {"uid": "b", "ledger_account": "1932", "reuse_cash_account_id": "existing-cash"},
    ],
  }


INPUT = callback_input("company", "user", "connection")
RECEIPT: dict[str, Any] = {
  "connection": {"id": "connection", "company_id": "company", "user_id": "user", "bank_name": "Bank"},
  "old_session_id": "old-session",
  "accounts": INPUT["accounts"],
  "superseded": [{"id": "old-connection", "session_id": "superseded-session"}],
}


class TestCheckedBankCallbackCalls:
  async def test_reads_the_exact_initiating_oauth_attempt_and_normalizes_fresh_null_metadata(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, company: UUID, user: User
  ) -> None:
    connection_id = await pending_attempt(session, company, user)
    rpc = Rpc(monkeypatch, {"token": "token", "connection": {"id": connection_id, "accounts_data": None}})
    snapshot = await read_bank_callback_configuration(session, company, user.id, connection_id, "oauth")
    assert snapshot["connection"]["accounts_data"] == []
    assert rpc.calls == [("read_bank_configuration", (company, connection_id))]
    # Another attempt (a stale OAuth state) is refused before any snapshot is read.
    with pytest.raises(CashAccountRpcError, match="BANK_CALLBACK_CHANGED"):
      await read_bank_callback_configuration(session, company, user.id, connection_id, "other-oauth")
    assert len(rpc.calls) == 1

  async def test_sends_the_snapshot_mirrors_and_shared_chart_metadata_through_one_finalizer(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = Rpc(monkeypatch, RECEIPT)
    assert await finalize_bank_callback(session, INPUT) == RECEIPT
    assert len(rpc.calls) == 1
    name, args = rpc.calls[0]
    assert name == "finalize_bank_callback"
    company, user, connection, oauth, token, session_id, expires, accounts, mirrors, chart, pairs = args
    assert (company, user, connection, oauth, token, session_id, expires) == ("company", "user", "connection", "oauth", "token", "new-session", None)
    assert (accounts, mirrors, pairs) == (INPUT["accounts"], INPUT["mirrors"], {})
    assert [(c["account_number"], c["account_name"]) for c in chart] == [("1930", "Företagskonto"), ("1932", "Bankkonto EUR")]

  @pytest.mark.parametrize("code", ["PT409", "P0002", "42501", "22023"])
  async def test_preserves_database_refusals(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, company: UUID, user: User, code: str) -> None:
    connection_id = await pending_attempt(session, company, user)
    Rpc(monkeypatch, error=CashAccountRpcError("Refused", code))
    with pytest.raises(Exception) as read_error:
      await read_bank_callback_configuration(session, company, user.id, connection_id, "oauth")
    assert getattr(read_error.value, "code", None) == code
    with pytest.raises(Exception) as finalize_error:
      await finalize_bank_callback(session, INPUT)
    assert getattr(finalize_error.value, "code", None) == code

  @pytest.mark.parametrize(
    "invalid",
    [
      None,
      {k: v for k, v in RECEIPT.items() if k != "old_session_id"},
      {**RECEIPT, "connection": {**RECEIPT["connection"], "company_id": "other"}},
      {**RECEIPT, "superseded": [{}]},
    ],
    ids=["null", "no-old-session", "other-company", "bad-superseded"],
  )
  async def test_refuses_malformed_finalization_receipt(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, invalid: Any) -> None:
    Rpc(monkeypatch, invalid)
    with pytest.raises(Exception, match="receipt missing"):
      await finalize_bank_callback(session, INPUT)

  async def test_refuses_a_mirror_for_an_unknown_account_before_invoking_the_database(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpc(monkeypatch, RECEIPT)
    with pytest.raises(Exception, match="mirror account missing"):
      await finalize_bank_callback(session, {**INPUT, "mirrors": [{**INPUT["mirrors"][0], "uid": "missing"}]})
    assert rpc.calls == []

  @pytest.mark.parametrize(
    "invalid",
    [None, {"token": "token", "connection": {"id": "wrong", "accounts_data": []}}, {"token": "token", "connection": {"id": "<self>", "accounts_data": {}}}],
    ids=["null", "wrong-id", "object-accounts"],
  )
  async def test_refuses_malformed_snapshot(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, company: UUID, user: User, invalid: Any) -> None:
    connection_id = await pending_attempt(session, company, user)
    if invalid and invalid["connection"]["id"] == "<self>":
      invalid = {**invalid, "connection": {**invalid["connection"], "id": connection_id}}
    Rpc(monkeypatch, invalid)
    with pytest.raises(Exception, match="snapshot missing"):
      await read_bank_callback_configuration(session, company, user.id, connection_id, "oauth")
