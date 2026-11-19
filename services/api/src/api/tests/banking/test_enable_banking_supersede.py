"""Port of src/extensions/general/enable-banking/__tests__/supersede.test.ts (7 cases, 9 rows): supersedeSiblingConnections
(api.open_banking.supersede).

As in the TS, the RPCs answer what each case sets up and are recorded in call order (read_bank_configuration,
supersede_bank_connections, claim/finish_bank_session_revocation, the provider's deleteSession), and the event bus
is spied. The supersede RPC's own behavior is covered through the callback (test_enable_banking_callback*). A refused
RPC is the CashAccountRpcError it raises (message and SQLSTATE code).
"""

from typing import Any

import pytest
from api.auth import bank_session_revocation as revocation
from api.cash_accounts import configuration
from api.cash_accounts.manage import CashAccountRpcError
from api.events.bus import event_bus
from api.open_banking import api_client, supersede
from api.open_banking.supersede import supersede_sibling_connections
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS = [{"uid": "new-uid", "iban": "SE1234", "currency": "SEK", "dedup_scope": "legacy-scope"}]
INPUT = {
  "companyId": "company-1",
  "userId": "user-1",
  "newConnectionId": "new-1",
  "bankName": "Test bank",
  "newSessionId": "new-session",
  "newAccounts": ACCOUNTS,
  "preserveDedupScopeUids": ["new-uid"],
}


class Harness:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[str] = []
    self.supersede_args: dict[str, Any] | None = None
    self.error: Exception | None = None
    self.read_error: Exception | None = None
    self.shared = False
    self.no_siblings = False
    self.missing = False
    self.delete_calls: list[str] = []
    self.delete_error: Exception | None = None
    self.finish_args: list[dict[str, Any]] = []
    self.events: list[Any] = []

    async def read(_session: Any, company_id: Any, connection_id: Any) -> dict[str, Any]:
      self.calls.append("read_bank_configuration")
      if self.read_error is not None:
        raise self.read_error
      return {
        "token": "snapshot-token",
        "connection": {"id": "new-1", "bank_name": "Test bank", "status": "pending_selection", "session_id": "new-session", "accounts_data": ACCOUNTS},
      }

    async def supersede_rpc(_session: Any, company_id: Any, user_id: Any, connection_id: Any, token: Any, session_id: Any, preserve: Any) -> Any:
      self.calls.append("supersede_bank_connections")
      self.supersede_args = {
        "p_company_id": company_id,
        "p_user_id": user_id,
        "p_connection_id": connection_id,
        "p_expected_token": token,
        "p_expected_session_id": session_id,
        "p_preserve_scope_uids": preserve,
      }
      if self.error is not None:
        raise self.error
      if self.missing:
        return None
      superseded = [] if self.no_siblings else [{"id": "old-1", "session_id": "old-session"}, {"id": "old-2", "session_id": "old-session"}]
      return {"accounts": ACCOUNTS, "superseded": superseded}

    async def claim(_session: Any, provider: str, session_id: str) -> Any:
      self.calls.append("claim_bank_session_revocation")
      return {"claimed": False, "reason": "shared"} if self.shared else {"claimed": True, "token": "claim-token"}

    async def finish(_session: Any, provider: str, session_id: str, token: str, succeeded: bool) -> bool:
      self.calls.append("finish_bank_session_revocation")
      self.finish_args.append({"p_provider": provider, "p_session_id": session_id, "p_claim_token": token, "p_succeeded": succeeded})
      return True

    async def delete_session(session_id: str) -> None:
      self.calls.append("provider")
      self.delete_calls.append(session_id)
      if self.delete_error is not None:
        raise self.delete_error

    async def emit(evt: Any, session: Any = None) -> None:
      self.events.append(evt)

    monkeypatch.setattr(configuration, "read_bank_configuration_rpc", read)
    monkeypatch.setattr(supersede, "supersede_bank_connections", supersede_rpc)
    monkeypatch.setattr(revocation, "claim_bank_session_revocation", claim)
    monkeypatch.setattr(revocation, "finish_bank_session_revocation", finish)
    monkeypatch.setattr(api_client, "delete_session", delete_session)
    monkeypatch.setattr(event_bus, "emit", emit)

  def wire(self) -> list[dict[str, Any]]:
    return [{"type": e.type, "payload": e.payload.to_wire()} for e in self.events]


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Harness:
  return Harness(monkeypatch)


class TestCheckedAtomicSiblingSupersession:
  async def test_commits_the_complete_transition_before_one_guarded_revoke_per_released_consent_and_returns_committed_accounts(
    self, h: Harness, session: AsyncSession
  ) -> None:
    result = await supersede_sibling_connections(session, INPUT)
    assert result == {"supersededIds": ["old-1", "old-2"], "accounts": ACCOUNTS}
    assert h.supersede_args == {
      "p_company_id": "company-1",
      "p_user_id": "user-1",
      "p_connection_id": "new-1",
      "p_expected_token": "snapshot-token",
      "p_expected_session_id": "new-session",
      "p_preserve_scope_uids": ["new-uid"],
    }
    assert h.delete_calls == ["old-session"]
    assert h.calls == ["read_bank_configuration", "supersede_bank_connections", "claim_bank_session_revocation", "provider", "finish_bank_session_revocation"]
    assert len(h.events) == 2
    assert {
      "type": "bank_connection.superseded",
      "payload": {"connectionId": "old-1", "supersededById": "new-1", "bankName": "Test bank", "userId": "user-1", "companyId": "company-1"},
    } in h.wire()

  @pytest.mark.parametrize(
    ("label", "code", "message"),
    [
      ("stale topology", "PT409", "BANK_CONFIGURATION_CHANGED"),
      ("late database failure", "XX000", "carry failed"),
      ("actor denial", "42501", "BANK_SUPERSEDE_ACTOR_DENIED"),
    ],
  )
  async def test_propagates_without_provider_work_or_events(self, h: Harness, session: AsyncSession, label: str, code: str, message: str) -> None:
    h.error = CashAccountRpcError(message, code)
    with pytest.raises(CashAccountRpcError) as raised:
      await supersede_sibling_connections(session, INPUT)
    assert (raised.value.code, str(raised.value)) == (code, message)
    assert h.calls == ["read_bank_configuration", "supersede_bank_connections"]
    assert h.delete_calls == []
    assert h.events == []

  async def test_propagates_a_failed_snapshot_read(self, h: Harness, session: AsyncSession) -> None:
    h.read_error = CashAccountRpcError("read failed", "XX000")
    with pytest.raises(CashAccountRpcError) as raised:
      await supersede_sibling_connections(session, INPUT)
    assert raised.value.code == "XX000"
    assert h.calls == ["read_bank_configuration"]
    assert h.delete_calls == []

  async def test_does_not_treat_a_missing_receipt_as_committed_success(self, h: Harness, session: AsyncSession) -> None:
    h.missing = True
    with pytest.raises(RuntimeError, match="receipt missing"):
      await supersede_sibling_connections(session, INPUT)
    assert h.delete_calls == []

  async def test_retains_a_consent_still_held_in_another_company(self, h: Harness, session: AsyncSession) -> None:
    h.shared = True
    assert len((await supersede_sibling_connections(session, INPUT))["supersededIds"]) == 2
    assert h.delete_calls == []

  async def test_keeps_the_committed_receipt_if_upstream_revocation_fails(self, h: Harness, session: AsyncSession) -> None:
    h.delete_error = RuntimeError("provider unavailable")
    assert len((await supersede_sibling_connections(session, INPUT))["supersededIds"]) == 2
    assert h.calls[-1] == "finish_bank_session_revocation"
    assert h.finish_args[-1] == {"p_provider": "enablebanking", "p_session_id": "old-session", "p_claim_token": "claim-token", "p_succeeded": False}

  async def test_does_no_upstream_work_for_an_idempotent_repeat(self, h: Harness, session: AsyncSession) -> None:
    h.no_siblings = True
    assert await supersede_sibling_connections(session, INPUT) == {"supersededIds": [], "accounts": ACCOUNTS}
    assert h.calls == ["read_bank_configuration", "supersede_bank_connections"]
