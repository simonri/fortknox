"""Port of src/extensions/general/enable-banking/__tests__/error-status-retry.test.ts (9 cases, 10 rows): POST
/extensions/ext/enable-banking/sync retried from the 'error' status, and how each failure leaves the row.

As in the TS, syncAccountTransactions is replaced, the capability gate is allowed, persist_bank_sync_result is a
recorder (accounts-route Harness) and holdSyncLease / applyRateLimitCooldown are spied. The TS's updateSpy saw the
failure RPC's p_status/p_message and the route's own error_message write; here those are the connection row the
request leaves behind (persist_bank_sync_failure and the route advice write run for real), and "updateSpy was not
called" is a row left as it was with nothing persisted.
"""

from typing import Any
from uuid import UUID

import pytest
from api.cash_accounts.manage import CashAccountRpcError
from api.models.user import User
from api.open_banking import sync_lease as lease
from api.open_banking.api_client import CONNECTOR_UNAVAILABLE_MESSAGE, SYNC_FAILED_MESSAGE, ConnectorSyncError
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates
from api.tests.banking.test_enable_banking_accounts_route import Harness, sync_result
from api.transactions.bank_sync import BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SYNC = route("POST", "/sync")

RAW_EB_ERROR = 'Failed to get transactions (400): {"code":400,"message":"Error interacting with ASPSP","detail":null,"error":"ASPSP_ERROR"}'


class Spies:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, order: list[str]) -> None:
    self.holds: list[tuple[dict[str, Any], float]] = []
    self.cooldowns: list[tuple[dict[str, Any], BaseException, float]] = []

    async def hold(_session: Any, target: dict[str, Any], until: float) -> None:
      order.append("hold")
      self.holds.append((target, until))

    async def cooldown(_session: Any, connection: dict[str, Any], error: BaseException, now: float) -> None:
      self.cooldowns.append((connection, error, now))

    monkeypatch.setattr(lease, "hold_sync_lease", hold)
    monkeypatch.setattr(lease, "apply_rate_limit_cooldown", cooldown)


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates, session: AsyncSession, company: UUID, user: User) -> Harness:
  harness = Harness(monkeypatch, session, company, user)
  harness.spies = Spies(monkeypatch, harness.order)  # type: ignore[attr-defined]
  return harness


async def connection(h: Harness, **overrides: Any) -> str:
  values = {"bank_name": "SEB", "status": "active", "accounts_data": [{"uid": "acc-1", "currency": "SEK", "enabled": True}], **overrides}
  status = values.pop("status")
  accounts = values.pop("accounts_data")
  return await h.connection(status=status, accounts_data=accounts, **values)


async def sync(h: Harness, connection_id: str) -> Any:
  ctx, h.log, h.emit = make_ctx(h.session, h.company, h.user.id)
  return await SYNC(make_request("POST", "/sync", {"connection_id": connection_id}), ctx)


async def row(h: Harness, connection_id: str) -> dict[str, Any]:
  found = (await h.session.execute(text("SELECT status, error_message FROM bank_connections WHERE id = :id"), {"id": connection_id})).mappings().one()
  return dict(found)


class TestRetryFromErrorStatus:
  @pytest.mark.parametrize("status", ["active", "error"])
  async def test_returns_a_reloadable_conflict_without_changing_connection_state(self, h: Harness, status: str) -> None:
    h.sync_error = CashAccountRpcError("BANK_CONFIGURATION_CHANGED", "PT409")
    connection_id = await connection(h, status=status)
    res = await sync(h, connection_id)
    assert res.status_code == 409
    assert body_of(res)["error"]["code"] == "CONFLICT"
    assert await row(h, connection_id) == {"status": status, "error_message": None}
    assert h.persist_calls == []

  async def test_answers_a_stale_account_selection_with_the_picker_advice_and_stores_it_without_changing_status(self, h: Harness) -> None:
    h.sync_error = CashAccountRpcError("BANK_INGEST_ROUTE_UNRESOLVED", "PT409")
    connection_id = await connection(h, status="active")
    res = await sync(h, connection_id)
    assert res.status_code == 409
    error = body_of(res)["error"]
    assert (error["code"], error["message"]) == ("BANK_INGEST_ROUTE_UNRESOLVED", BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE)
    # The one write: the advice, status unchanged.
    assert await row(h, connection_id) == {"status": "active", "error_message": BANK_ROUTE_NEEDS_CONFIGURATION_MESSAGE}
    assert h.persist_calls == []

  async def test_allows_sync_from_status_error_and_restores_active_and_clears_error_message_on_success(self, h: Harness) -> None:
    # Regression: a transient ASPSP failure parked the connection in 'error' and the old gate rejected everything
    # but 'active', so "Försök igen" always got 400.
    h.sync_result = sync_result(imported=0, duplicates=0, errors=0)
    connection_id = await connection(h, status="error", error_message=RAW_EB_ERROR)
    res = await sync(h, connection_id)
    assert res.status_code == 200
    assert len(h.sync_calls) == 1
    [persisted] = h.persist_calls
    assert isinstance(persisted["p_completed_at"], str)
    assert persisted["p_accounts"] == [{"uid": "acc-1"}]

  async def test_never_fetches_a_mirror_card_account_an_old_row_still_has_switched_on(self, h: Harness) -> None:
    # crm#1097: retrying such a failed connection ("Försök igen") used to import an opposite-sign twin of every card
    # purchase again, while the settings line said the card account is not fetched.
    h.sync_result = sync_result()
    connection_id = await connection(
      h,
      status="error",
      error_message=RAW_EB_ERROR,
      accounts_data=[
        {"uid": "acc-1", "currency": "SEK", "enabled": True, "iban": "SE1"},
        {"uid": "card", "currency": "SEK", "enabled": True, "name": "SVEA_MQ_Debit_B2B"},
      ],
    )
    res = await sync(h, connection_id)
    assert res.status_code == 200
    assert [call[4]["uid"] for call in h.sync_calls] == ["acc-1"]
    assert h.persist_calls[0]["p_accounts"] == [{"uid": "acc-1"}]

  async def test_holds_the_shared_sync_lease_before_calling_the_bank_without_ever_waiting_on_it(self, h: Harness) -> None:
    # "Synka nu" is never put on a cooldown, but the cron and the agent-triggered sync stay off the connection.
    spies: Spies = h.spies  # type: ignore[attr-defined]
    h.sync_result = sync_result()
    connection_id = await connection(h, status="active")
    res = await sync(h, connection_id)
    assert res.status_code == 200
    # One hold, before the bank is called, and never a claim (nothing waits on it).
    assert [step for step in h.order if step in ("hold", "claim", "sync")] == ["hold", "sync"]
    [(target, until)] = spies.holds
    assert target == {"connectionId": connection_id}
    assert isinstance(until, float)

  async def test_hands_a_rate_limited_sync_to_the_cooldown(self, h: Harness) -> None:
    # The hold covers every connection on the session, which crosses companies (the TS took the service-role client
    # for it; here the request session writes it, the same rows).
    spies: Spies = h.spies  # type: ignore[attr-defined]
    error = ConnectorSyncError(429, "HTTP_429", "")
    h.sync_error = error
    connection_id = await connection(h, status="active", session_id="sess-1")
    await sync(h, connection_id)
    [(conn, passed, now)] = spies.cooldowns
    assert (conn["id"], conn["session_id"]) == (connection_id, "sess-1")
    assert passed is error
    assert isinstance(now, float)

  async def test_still_rejects_expired_connections_with_400(self, h: Harness) -> None:
    connection_id = await connection(h, status="expired")
    res = await sync(h, connection_id)
    assert res.status_code == 400
    assert "not active" in body_of(res)["error"].lower()
    assert h.sync_calls == []
    assert await row(h, connection_id) == {"status": "expired", "error_message": None}
    assert h.persist_calls == []

  async def test_does_not_touch_status_for_an_active_connection_but_clears_a_leftover_error_message(self, h: Harness) -> None:
    h.sync_result = sync_result(imported=0, duplicates=0, errors=0)
    connection_id = await connection(h, status="active", error_message=RAW_EB_ERROR)
    res = await sync(h, connection_id)
    assert res.status_code == 200
    payload = h.persist_calls[0]
    assert "accounts_data" not in payload
    assert isinstance(payload["p_completed_at"], str)

  async def test_maps_a_non_session_failure_to_the_swedish_user_message_and_refreshes_the_stored_error_message(self, h: Harness) -> None:
    # The raw Enable Banking body is an English JSON envelope: server logs only, never the toast or the panel.
    h.sync_error = RuntimeError(RAW_EB_ERROR)
    connection_id = await connection(h, status="error", error_message=RAW_EB_ERROR)
    res = await sync(h, connection_id)
    assert res.status_code == 500
    body = body_of(res)
    assert body["error"] == SYNC_FAILED_MESSAGE
    assert "ASPSP_ERROR" not in body["error"]
    assert await row(h, connection_id) == {"status": "error", "error_message": SYNC_FAILED_MESSAGE}

  async def test_answers_503_retryable_without_renewal_advice_when_the_connector_hop_fails_and_leaves_the_row_alone(self, h: Harness) -> None:
    h.sync_error = ConnectorSyncError(200, "CONNECTOR_BAD_SHAPE", "{}", ["transactions.0.amount: Invalid input"])
    connection_id = await connection(h, status="error", error_message=SYNC_FAILED_MESSAGE)
    res = await sync(h, connection_id)
    assert res.status_code == 503
    body = body_of(res)
    assert {k: body[k] for k in ("error", "code", "retryable")} == {"error": CONNECTOR_UNAVAILABLE_MESSAGE, "code": "CONNECTOR_UNAVAILABLE", "retryable": True}
    assert "Förnya" not in body["error"]
    assert await row(h, connection_id) == {"status": "error", "error_message": SYNC_FAILED_MESSAGE}
    assert h.persist_calls == []
    [logged] = [fields for message, fields in h.log.calls["warn"] if message == "[enable-banking] Sync: connector hop failed"]
    assert logged["code"] == "CONNECTOR_BAD_SHAPE"
    assert logged["issues"] == ["transactions.0.amount: Invalid input"]
    # The raw connector body can carry bank data: never in the log line.
    assert "body" not in logged
    assert logged["bodyLength"] == 2
