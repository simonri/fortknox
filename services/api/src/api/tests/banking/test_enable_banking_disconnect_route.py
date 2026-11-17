"""Port of src/extensions/general/enable-banking/__tests__/disconnect-route.test.ts (13 cases, 19 rows): DELETE
/extensions/ext/enable-banking/disconnect, the atomic disconnect.

As in the TS, the configuration read (read_bank_configuration), the disconnect (disconnect_bank_connection, mcp's RPC),
the all-company revocation claim and finish (api.auth.bank_session_revocation) and the provider DELETE are replaced,
each recording its step; the rate limiter is replaced (allowed).
"""

from typing import Any
from uuid import UUID

import pytest
from api.auth import bank_session_revocation as revocation
from api.auth.bank_session_revocation import BankSessionRevocationError
from api.cash_accounts import configuration
from api.cash_accounts.manage import CashAccountRpcError
from api.mcp import service as mcp_service
from api.models.user import User
from api.open_banking import api_client
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route, without_company, without_user
from api.tests.banking.enable_banking_harness import gates as gates  # noqa: F401 - the fixture
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONNECTION_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
RECEIPT = {"connection_id": CONNECTION_ID, "session_id": "released-session", "bank_name": "Test bank", "released_cash_accounts": 2}


class Harness:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.steps: list[str] = []
    self.rpc_calls: list[tuple[str, Any]] = []
    self.service_calls: list[tuple[str, Any]] = []
    self.read_error: Exception | None = None
    self.disconnect_error: Exception | None = None
    self.no_session = False
    self.status = "active"
    self.claim: Any = {"claimed": True, "token": "claim-token"}
    self.claim_error: Exception | None = None
    self.provider_error: Exception | None = None
    self.provider_calls: list[str] = []

    async def read(_session: AsyncSession, company_id: Any, connection_id: Any) -> Any:
      self.steps.append("read_bank_configuration")
      self.rpc_calls.append(("read_bank_configuration", (str(company_id), str(connection_id))))
      if self.read_error is not None:
        raise self.read_error
      return {
        "token": "checked-token",
        "connection": {"id": CONNECTION_ID, "session_id": "observed-session", "status": self.status, "bank_name": "Test bank", "accounts_data": []},
      }

    async def disconnect(_session: AsyncSession, company_id: str, user_id: str, connection_id: str, token: str) -> Any:
      self.steps.append("disconnect_bank_connection")
      self.rpc_calls.append(
        ("disconnect_bank_connection", {"p_company_id": company_id, "p_user_id": user_id, "p_connection_id": connection_id, "p_expected_token": token})
      )
      if self.disconnect_error is not None:
        raise self.disconnect_error
      return {**RECEIPT, **({"session_id": None} if self.no_session else {})}

    async def claim(_session: AsyncSession, provider: str, session_id: str) -> Any:
      self.steps.append("claim_bank_session_revocation")
      self.service_calls.append(("claim_bank_session_revocation", {"p_provider": provider, "p_session_id": session_id}))
      if self.claim_error is not None:
        raise self.claim_error
      return self.claim

    async def finish(_session: AsyncSession, provider: str, session_id: str, token: str, succeeded: bool | None) -> bool:
      self.steps.append("finish_bank_session_revocation")
      self.service_calls.append(
        ("finish_bank_session_revocation", {"p_provider": provider, "p_session_id": session_id, "p_claim_token": token, "p_succeeded": succeeded})
      )
      return True

    async def delete_session(session_id: str) -> None:
      self.provider_calls.append(session_id)
      self.steps.append("provider")
      if self.provider_error is not None:
        raise self.provider_error

    monkeypatch.setattr(configuration, "read_bank_configuration_rpc", read)
    monkeypatch.setattr(mcp_service, "disconnect_bank_connection", disconnect)
    monkeypatch.setattr(revocation, "claim_bank_session_revocation", claim)
    monkeypatch.setattr(revocation, "finish_bank_session_revocation", finish)
    monkeypatch.setattr(api_client, "delete_session", delete_session)


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates) -> Harness:
  return Harness(monkeypatch)


def _request(body: Any = None) -> Any:
  return make_request("DELETE", "/disconnect", {"connection_id": CONNECTION_ID} if body is None else body)


DISCONNECT = route("DELETE", "/disconnect")


class TestAtomicDisconnectRoute:
  async def test_commits_both_database_changes_before_claiming_and_revoking_the_exact_released_consent(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    ctx, _, emit = make_ctx(session, company, user.id, steps=h.steps)
    result = await DISCONNECT(_request(), ctx)
    assert result.status_code == 200
    assert body_of(result) == {"success": True}
    assert h.rpc_calls[1] == (
      "disconnect_bank_connection",
      {"p_company_id": str(company), "p_user_id": str(user.id), "p_connection_id": CONNECTION_ID, "p_expected_token": "checked-token"},
    )
    assert h.provider_calls == ["released-session"]
    assert h.steps == [
      "read_bank_configuration",
      "disconnect_bank_connection",
      "claim_bank_session_revocation",
      "provider",
      "finish_bank_session_revocation",
      "emit",
    ]
    assert emit.wire() == [
      {
        "type": "bank_connection.revoked",
        "payload": {"connectionId": CONNECTION_ID, "bankName": "Test bank", "userId": str(user.id), "companyId": str(company)},
      }
    ]

  @pytest.mark.parametrize(
    ("label", "error", "status"),
    [
      ("stale configuration", CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409"), 409),
      ("cash release failure", CashAccountRpcError("release failed", "XX000"), 500),
      ("actor denial", CashAccountRpcError("BANK_DISCONNECT_ACTOR_DENIED", "42501"), 403),
    ],
    ids=["stale-configuration", "cash-release-failure", "actor-denial"],
  )
  async def test_refuses_without_provider_calls_or_events(
    self, label: str, error: Exception, status: int, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    h.disconnect_error = error
    ctx, _, emit = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), ctx)).status_code == status
    assert h.service_calls == []
    assert h.provider_calls == []
    assert emit.events == []

  async def test_returns_401_before_reading_when_unauthenticated(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), without_user(ctx))).status_code == 401
    assert h.rpc_calls == []

  @pytest.mark.parametrize("body", [{}, {"connection_id": 1}, {"connection_id": "invalid"}, None], ids=["empty", "number", "invalid", "null"])
  async def test_returns_400_for_invalid_input(self, body: Any, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    request = make_request("DELETE", "/disconnect", raw=b"null") if body is None else _request(body)
    assert (await DISCONNECT(request, ctx)).status_code == 400
    assert h.rpc_calls == []

  async def test_returns_400_for_malformed_json(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await DISCONNECT(make_request("DELETE", "/disconnect", raw=b"{"), ctx)).status_code == 400
    assert h.rpc_calls == []

  async def test_returns_400_without_company_context(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), without_company(ctx))).status_code == 400
    assert h.rpc_calls == []

  async def test_returns_404_for_a_missing_or_invisible_connection(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    h.read_error = CashAccountRpcError("BANK_CONNECTION_NOT_FOUND", "P0002")
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), ctx)).status_code == 404
    assert h.service_calls == []

  async def test_does_not_disguise_a_failed_snapshot_read_as_missing(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    h.read_error = CashAccountRpcError("read failed", "XX000")
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), ctx)).status_code == 500
    assert h.service_calls == []

  @pytest.mark.parametrize("reason", ["shared", "in-progress"])
  async def test_leaves_a_consent_untouched_after_committing_the_local_disconnect(
    self, reason: str, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    h.claim = {"claimed": False, "reason": reason}
    ctx, _, emit = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), ctx)).status_code == 200
    assert h.provider_calls == []
    assert len(emit.events) == 1

  async def test_keeps_a_pending_selection_disconnect_when_the_provider_session_is_already_closed(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    h.provider_error = RuntimeError("Failed to revoke session (400): CLOSED_SESSION")
    h.status = "pending_selection"
    ctx, log, _ = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), ctx)).status_code == 200
    assert h.steps.index("disconnect_bank_connection") < h.steps.index("claim_bank_session_revocation")
    assert h.provider_calls == ["released-session"]
    assert len(log.calls["warn"]) == 1
    assert log.calls["error"] == []

  async def test_keeps_the_committed_disconnect_when_the_provider_fails_and_records_that_failure(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    h.provider_error = RuntimeError("provider unavailable")
    ctx, log, emit = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), ctx)).status_code == 200
    assert h.service_calls[-1] == (
      "finish_bank_session_revocation",
      {"p_provider": "enablebanking", "p_session_id": "released-session", "p_claim_token": "claim-token", "p_succeeded": False},
    )
    assert len(log.calls["warn"]) == 1
    assert len(emit.events) == 1

  async def test_never_calls_the_provider_if_the_all_company_claim_fails(self, h: Harness, session: AsyncSession, company: UUID, user: User) -> None:
    h.claim_error = BankSessionRevocationError("BANK_SESSION_BUSY", "PT409")
    ctx, log, _ = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), ctx)).status_code == 200
    assert h.provider_calls == []
    assert len(log.calls["warn"]) == 1

  async def test_skips_upstream_work_when_the_committed_disconnect_released_no_session(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    h.no_session = True
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await DISCONNECT(_request(), ctx)).status_code == 200
    assert h.service_calls == []
    assert h.provider_calls == []
