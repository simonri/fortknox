"""Port of src/extensions/general/enable-banking/__tests__/supersede.test.ts (5 cases): finishBankSupersession
(api.open_banking.supersede).

As in the TS, the RPCs answer what each case sets up and are recorded in call order (claim/finish_bank_session_revocation,
the provider's deleteSession), and the event bus is spied. The supersede RPC's own behavior is covered through the
callback (test_enable_banking_callback*).
"""

from typing import Any

import pytest
from api.auth import bank_session_revocation as revocation
from api.events.bus import event_bus
from api.open_banking import api_client
from api.open_banking.supersede import finish_bank_supersession
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INPUT = {"companyId": "company-1", "userId": "user-1", "newConnectionId": "new-1", "bankName": "Test bank", "newSessionId": "new-session"}
SUPERSEDED = [{"id": "old-1", "session_id": "old-session"}, {"id": "old-2", "session_id": "old-session"}]


class Harness:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[str] = []
    self.shared = False
    self.delete_calls: list[str] = []
    self.delete_error: Exception | None = None
    self.finish_args: list[dict[str, Any]] = []
    self.events: list[Any] = []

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

    monkeypatch.setattr(revocation, "claim_bank_session_revocation", claim)
    monkeypatch.setattr(revocation, "finish_bank_session_revocation", finish)
    monkeypatch.setattr(api_client, "delete_session", delete_session)
    monkeypatch.setattr(event_bus, "emit", emit)

  def wire(self) -> list[dict[str, Any]]:
    return [{"type": e.type, "payload": e.payload.to_wire()} for e in self.events]


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Harness:
  return Harness(monkeypatch)


class TestFinishBankSupersession:
  async def test_revokes_each_released_consent_once_behind_its_claim_and_emits_one_event_per_superseded_sibling(
    self, h: Harness, session: AsyncSession
  ) -> None:
    await finish_bank_supersession(session, INPUT, SUPERSEDED)
    assert h.delete_calls == ["old-session"]
    assert h.calls == ["claim_bank_session_revocation", "provider", "finish_bank_session_revocation"]
    assert len(h.events) == 2
    assert {
      "type": "bank_connection.superseded",
      "payload": {"connectionId": "old-1", "supersededById": "new-1", "bankName": "Test bank", "userId": "user-1", "companyId": "company-1"},
    } in h.wire()

  async def test_never_revokes_the_session_the_new_connection_uses(self, h: Harness, session: AsyncSession) -> None:
    await finish_bank_supersession(session, INPUT, [{"id": "old-1", "session_id": "new-session"}, {"id": "old-2", "session_id": None}])
    assert h.calls == []
    assert h.delete_calls == []

  async def test_retains_a_consent_still_held_in_another_company(self, h: Harness, session: AsyncSession) -> None:
    h.shared = True
    await finish_bank_supersession(session, INPUT, SUPERSEDED)
    assert h.calls == ["claim_bank_session_revocation"]
    assert h.delete_calls == []

  async def test_records_a_failed_upstream_revocation_and_still_emits_the_events(self, h: Harness, session: AsyncSession) -> None:
    h.delete_error = RuntimeError("provider unavailable")
    await finish_bank_supersession(session, INPUT, SUPERSEDED)
    assert h.calls[-1] == "finish_bank_session_revocation"
    assert h.finish_args[-1] == {"p_provider": "enablebanking", "p_session_id": "old-session", "p_claim_token": "claim-token", "p_succeeded": False}
    assert len(h.events) == 2

  async def test_does_no_upstream_work_and_emits_nothing_when_nothing_was_superseded(self, h: Harness, session: AsyncSession) -> None:
    await finish_bank_supersession(session, INPUT, [])
    assert h.calls == []
    assert h.events == []
