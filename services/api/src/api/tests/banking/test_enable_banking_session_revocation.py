"""Port of src/extensions/general/enable-banking/__tests__/session-revocation.test.ts (6 cases, 9 rows):
revokeUnusedSession (api.open_banking.session_revocation, ported early by banking.api.01).

As in the TS, the claim and finish RPCs answer what each case queues (their own behavior is auth's,
tests/auth/test_pg_bank_session_revocation.py) and deleteSession is replaced; calls are recorded in order on one
list, the TS's invocationCallOrder. A refused RPC is the error it raises.
"""

from typing import Any

import pytest
from api.auth import bank_session_revocation as revocation
from api.open_banking import api_client
from api.open_banking.session_revocation import revoke_unused_session
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class RpcError(Exception):
  def __init__(self, message: str, code: str | None = None) -> None:
    super().__init__(message)
    self.code = code


class Harness:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.claim: Any = {"claimed": True, "token": "claim-token"}
    self.claim_error: Exception | None = None
    self.finish: Any = True
    self.finish_error: Exception | None = None
    self.delete_error: Exception | None = None

    async def claim(_session: Any, provider: str, session_id: str) -> Any:
      self.calls.append(("claim_bank_session_revocation", {"p_provider": provider, "p_session_id": session_id}))
      if self.claim_error is not None:
        raise self.claim_error
      return self.claim

    async def finish(_session: Any, provider: str, session_id: str, token: str, succeeded: bool) -> Any:
      self.calls.append(
        ("finish_bank_session_revocation", {"p_provider": provider, "p_session_id": session_id, "p_claim_token": token, "p_succeeded": succeeded})
      )
      if self.finish_error is not None:
        raise self.finish_error
      return self.finish

    async def delete_session(session_id: str) -> None:
      self.calls.append(("provider", {"sessionId": session_id}))
      if self.delete_error is not None:
        raise self.delete_error

    monkeypatch.setattr(revocation, "claim_bank_session_revocation", claim)
    monkeypatch.setattr(revocation, "finish_bank_session_revocation", finish)
    monkeypatch.setattr(api_client, "delete_session", delete_session)

  def names(self) -> list[str]:
    return [name for name, _ in self.calls]

  def provider_called(self) -> bool:
    return "provider" in self.names()


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Harness:
  return Harness(monkeypatch)


class TestCheckedProviderSessionRevocation:
  async def test_calls_the_provider_only_after_the_database_claim_and_records_success_afterward(self, h: Harness, session: AsyncSession) -> None:
    assert await revoke_unused_session(session, "session") == {"revoked": True}
    assert h.calls == [
      ("claim_bank_session_revocation", {"p_provider": "enablebanking", "p_session_id": "session"}),
      ("provider", {"sessionId": "session"}),
      ("finish_bank_session_revocation", {"p_provider": "enablebanking", "p_session_id": "session", "p_claim_token": "claim-token", "p_succeeded": True}),
    ]

  @pytest.mark.parametrize("reason", ["shared", "in-progress", "already-revoked"])
  async def test_does_not_call_the_provider_when_the_claim_says(self, h: Harness, session: AsyncSession, reason: str) -> None:
    h.claim = {"claimed": False, "reason": reason}
    assert await revoke_unused_session(session, "session") == {"revoked": reason == "already-revoked", "reason": reason}
    assert not h.provider_called()
    assert len(h.calls) == 1

  async def test_does_not_call_the_provider_after_a_database_conflict(self, h: Harness, session: AsyncSession) -> None:
    h.claim_error = RpcError("Busy", "PT409")
    with pytest.raises(RpcError) as raised:
      await revoke_unused_session(session, "session")
    assert raised.value.code == "PT409"
    assert not h.provider_called()

  async def test_does_not_call_the_provider_without_a_valid_claim_receipt(self, h: Harness, session: AsyncSession) -> None:
    h.claim = None
    with pytest.raises(Exception, match="claim missing"):
      await revoke_unused_session(session, "session")
    assert not h.provider_called()

  async def test_records_failure_and_preserves_the_provider_error(self, h: Harness, session: AsyncSession) -> None:
    h.delete_error = RuntimeError("Provider unavailable")
    with pytest.raises(RuntimeError, match="Provider unavailable"):
      await revoke_unused_session(session, "session")
    name, args = h.calls[-1]
    assert name == "finish_bank_session_revocation"
    assert args["p_succeeded"] is False

  @pytest.mark.parametrize("failure", ["error", "changed"])
  async def test_does_not_report_success_when_completion_is(self, h: Harness, session: AsyncSession, failure: str) -> None:
    if failure == "changed":
      h.finish = False
    else:
      h.finish_error = RpcError("Write unavailable")
    with pytest.raises(Exception, match="completion changed" if failure == "changed" else "Write unavailable"):
      await revoke_unused_session(session, "session")
