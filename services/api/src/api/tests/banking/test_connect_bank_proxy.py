"""Port of src/app/api/connect/bank/[...path]/__tests__/route.test.ts (18): the Enable Banking proxy for self-hosted
instances.

As in the TS, the connector wrapper (withConnectorAuth), the Enable Banking JWT, the upstream budget, the ledger and
the connector-state signer are replaced (they are mcp's, stubs here until mcp lands), and `fetch` is the global the
proxy forwards through. Requests run through the mounted /connect/bank route.
"""

import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from api.common import fetch as fetch_module
from api.mcp import service as connect
from api.settings import settings
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio


def default_key() -> connect.ValidatedConnectorKey:
  return connect.ValidatedConnectorKey(
    id="key-1",
    org_number="5561234567",
    instance_url="https://bokforing.example.se",
    scopes=["bank_sync"],
    status="active",
    current_period_end=None,
    limits={"bank_connections_per_company": 1, "skv_connections_per_company": 1, "sync_min_interval_s": 0},
  )


def verify(token: str) -> dict[str, Any]:
  if token == "ck1.signed.state":
    return {"ok": True, "payload": {"kid": "key-1", "svc": "bank", "ret": "https://bokforing.example.se/cb", "st": "s", "cref": "company-1", "iat": 0}}
  if token == "ck1.other-key.state":
    return {"ok": True, "payload": {"kid": "key-OTHER", "svc": "bank", "ret": "x", "st": "s", "cref": "c", "iat": 0}}
  return {"ok": False, "reason": "malformed"}


class Harness:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.key = default_key()
    self.budget = AsyncMock(return_value={"ok": True})
    self.ledger = {
      name: AsyncMock(return_value=None)
      for name in (
        "count_held_connections",
        "delete_pending_connection_by_id",
        "create_pending_connection",
        "activate_by_pending_state",
        "find_by_handle",
        "find_pending_by_state",
        "find_by_account_uid",
        "revoke_by_handle",
        "touch_connection",
      )
    }
    self.fetch_calls: list[tuple[str, dict[str, Any]]] = []
    self.fetch_queue: list[httpx.Response] = []

    def with_connector_auth(operation: str, handler: Callable[..., Any], **_: Any) -> Callable[..., Any]:
      async def wrapped(request: Any) -> Any:
        log = MagicMock()
        return await handler(request, connect.ConnectorContext(request_id="conn_test", log=log, session=None, key=self.key))

      return wrapped

    async def fetch(url: str, init: dict[str, Any] | None = None) -> httpx.Response:
      self.fetch_calls.append((url, dict(init or {})))
      return self.fetch_queue.pop(0)

    monkeypatch.setattr(connect, "with_connector_auth", with_connector_auth)
    monkeypatch.setattr(connect, "get_authorization_header", lambda: "Bearer eb-jwt")
    monkeypatch.setattr(connect, "reserve_upstream", self.budget)
    for name, mock in self.ledger.items():
      monkeypatch.setattr(connect, name, mock)
    monkeypatch.setattr(connect, "sign_connector_state", lambda payload: "ck1.signed.state")
    monkeypatch.setattr(connect, "verify_connector_state", verify)
    monkeypatch.setattr(fetch_module, "fetch", fetch)
    monkeypatch.setattr(settings, "ENABLE_BANKING_API_URL_PRODUCTION", "")
    monkeypatch.setattr(settings, "ENABLE_BANKING_API_URL", "https://api.enablebanking.com")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.gnubok.se")

  def eb_ok(self, body: Any, status: int = 200) -> None:
    self.fetch_queue.append(httpx.Response(status, content=json.dumps(body).encode(), headers={"content-type": "application/json"}))


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Harness:
  return Harness(monkeypatch)


@pytest_asyncio.fixture
async def proxy(app: FastAPI) -> Any:
  async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.gnubok.se") as c:

    async def call(
      method: str, path: str, body: Any = None, headers: dict[str, str] | None = None, *, company: bool = True, raw: str | None = None
    ) -> httpx.Response:
      hdrs = {**({"x-connector-company": "company-1"} if company else {}), **(headers or {})}
      content = raw if raw is not None else (json.dumps(body) if body is not None else None)
      return await c.request(method, f"/connect/bank{path}", content=content, headers=hdrs)

    yield call


class TestBankProxy:
  async def test_403s_when_the_key_lacks_the_bank_sync_scope(self, h: Harness, proxy: Any) -> None:
    h.key.scopes = []
    res = await proxy("GET", "/aspsps")
    assert res.status_code == 403
    assert res.json()["code"] == "CONNECTOR_SCOPE_MISSING"
    assert h.fetch_calls == []

  async def test_forwards_get_aspsps_with_the_eb_jwt(self, h: Harness, proxy: Any) -> None:
    h.eb_ok({"aspsps": []})
    res = await proxy("GET", "/aspsps?country=SE")
    assert res.status_code == 200
    url, init = h.fetch_calls[0]
    assert url == "https://api.enablebanking.com/aspsps?country=SE"
    assert init["headers"]["Authorization"] == "Bearer eb-jwt"
    assert init["redirect"] == "error"

  async def test_refuses_an_unknown_path(self, h: Harness, proxy: Any) -> None:
    res = await proxy("GET", "/accounts")
    assert res.status_code == 403
    assert res.json()["code"] == "CONNECTOR_PATH_NOT_ALLOWED"

  async def test_post_auth_rewrites_redirect_and_state_checks_quota_records_a_pending_row(self, h: Harness, proxy: Any) -> None:
    h.ledger["count_held_connections"].return_value = 0
    h.ledger["create_pending_connection"].return_value = "p1"
    h.eb_ok({"url": "https://bank.example/consent", "authorization_id": "a1"})
    res = await proxy(
      "POST",
      "/auth",
      {"aspsp": {"name": "SEB", "country": "SE"}, "redirect_url": "https://bokforing.example.se/api/extensions/enable-banking/callback", "state": "inst-state"},
    )
    assert res.status_code == 200
    params = h.ledger["create_pending_connection"].call_args.args[1]
    assert params == {"keyId": "key-1", "service": "bank", "companyRef": "company-1", "provider": "SEB", "pendingState": "ck1.signed.state"}
    body = json.loads(h.fetch_calls[0][1]["body"])
    assert body["redirect_url"] == "https://app.gnubok.se/extensions/enable-banking/callback"
    assert body["state"] == "ck1.signed.state"

  async def test_post_auth_rejects_a_redirect_url_off_the_pinned_instance(self, h: Harness, proxy: Any) -> None:
    res = await proxy("POST", "/auth", {"aspsp": {"name": "SEB", "country": "SE"}, "redirect_url": "https://evil.example.com/cb", "state": "s"})
    assert res.status_code == 400
    assert res.json()["code"] == "CONNECTOR_REDIRECT_INVALID"
    h.ledger["create_pending_connection"].assert_not_called()

  async def test_post_auth_403s_when_the_per_company_quota_is_reached(self, h: Harness, proxy: Any) -> None:
    h.ledger["count_held_connections"].return_value = 1
    res = await proxy("POST", "/auth", {"aspsp": {"name": "SEB", "country": "SE"}, "redirect_url": "https://bokforing.example.se/cb", "state": "s"})
    assert res.status_code == 403
    assert res.json()["code"] == "CONNECTOR_QUOTA_EXCEEDED"
    assert res.json()["limit"] == 1
    assert h.fetch_calls == []

  async def test_post_auth_rolls_back_its_own_reservation_when_the_post_insert_recount_exceeds_the_limit(self, h: Harness, proxy: Any) -> None:
    # Two concurrent /auth calls both pre-count 0; the re-count after insert sees both reservations and the loser
    # deletes its own row.
    h.ledger["count_held_connections"].side_effect = [0, 2]
    h.ledger["create_pending_connection"].return_value = "p-race"
    res = await proxy("POST", "/auth", {"aspsp": {"name": "SEB", "country": "SE"}, "redirect_url": "https://bokforing.example.se/cb", "state": "s"})
    assert res.status_code == 403
    assert res.json()["code"] == "CONNECTOR_QUOTA_EXCEEDED"
    assert h.ledger["delete_pending_connection_by_id"].call_args.args[1] == "p-race"

  async def test_post_auth_400s_without_the_company_header(self, h: Harness, proxy: Any) -> None:
    res = await proxy("POST", "/auth", raw="{}", company=False)
    assert res.status_code == 400
    assert res.json()["code"] == "CONNECTOR_COMPANY_MISSING"

  async def test_post_sessions_activates_the_ledger_row_from_the_connector_state(self, h: Harness, proxy: Any) -> None:
    h.ledger["find_pending_by_state"].return_value = {"id": "p1", "status": "pending"}
    h.ledger["activate_by_pending_state"].return_value = {"id": "p1", "status": "active"}
    h.eb_ok({"session_id": "sess-9", "accounts": [{"uid": "acc-1"}, {"uid": "acc-2"}]})
    res = await proxy("POST", "/sessions", {"code": "auth-code", "connector_state": "ck1.signed.state"})
    assert res.status_code == 200
    assert h.ledger["activate_by_pending_state"].call_args.args[1] == {
      "keyId": "key-1",
      "pendingState": "ck1.signed.state",
      "handle": "sess-9",
      "accountUids": ["acc-1", "acc-2"],
    }

  async def test_post_sessions_refuses_an_invalid_or_foreign_connector_state_before_touching_eb(self, h: Harness, proxy: Any) -> None:
    res = await proxy("POST", "/sessions", {"code": "c", "connector_state": "garbage"})
    assert res.status_code == 400
    assert res.json()["code"] == "CONNECTOR_STATE_INVALID"
    res = await proxy("POST", "/sessions", {"code": "c", "connector_state": "ck1.other-key.state"})
    assert res.status_code == 403
    h.ledger["find_pending_by_state"].return_value = None
    res = await proxy("POST", "/sessions", {"code": "c", "connector_state": "ck1.signed.state"})
    assert res.status_code == 404
    assert h.fetch_calls == []

  async def test_post_sessions_closes_the_upstream_session_and_409s_when_the_state_was_consumed_concurrently(self, h: Harness, proxy: Any) -> None:
    h.ledger["find_pending_by_state"].return_value = {"id": "p1", "status": "pending"}
    h.ledger["activate_by_pending_state"].return_value = None
    h.eb_ok({"session_id": "sess-dup", "accounts": []})
    h.fetch_queue.append(httpx.Response(204))  # the revoking DELETE
    res = await proxy("POST", "/sessions", {"code": "c", "connector_state": "ck1.signed.state"})
    assert res.status_code == 409
    assert res.json()["code"] == "CONNECTOR_STATE_CONSUMED"
    assert "/sessions/sess-dup" in h.fetch_calls[1][0]
    assert h.fetch_calls[1][1]["method"] == "DELETE"

  async def test_get_sessions_id_requires_ownership(self, h: Harness, proxy: Any) -> None:
    h.ledger["find_by_handle"].side_effect = [None, {"id": "l1"}]
    assert (await proxy("GET", "/sessions/sess-x")).status_code == 404
    h.eb_ok({"session_id": "sess-x"})
    assert (await proxy("GET", "/sessions/sess-x")).status_code == 200
    assert h.ledger["touch_connection"].call_args.args[1] == "l1"

  async def test_get_accounts_uid_transactions_requires_account_ownership(self, h: Harness, proxy: Any) -> None:
    h.ledger["find_by_account_uid"].side_effect = [None, {"id": "l2"}]
    assert (await proxy("GET", "/accounts/acc-1/transactions")).status_code == 404
    h.eb_ok({"transactions": []})
    res = await proxy("GET", "/accounts/acc-1/transactions?date_from=2026-01-01")
    assert res.status_code == 200
    assert h.fetch_calls[0][0] == "https://api.enablebanking.com/accounts/acc-1/transactions?date_from=2026-01-01"

  async def test_forwards_the_banks_retry_after_on_a_429_so_the_installation_can_honour_it(self, h: Harness, proxy: Any) -> None:
    h.ledger["find_by_account_uid"].return_value = {"id": "l2"}
    h.fetch_queue.append(
      httpx.Response(
        429,
        content=json.dumps({"code": 429, "error": "ASPSP_RATE_LIMIT_EXCEEDED"}).encode(),
        headers={"content-type": "application/json", "retry-after": "1800"},
      )
    )
    res = await proxy("GET", "/accounts/acc-1/transactions")
    assert res.status_code == 429
    assert res.headers["Retry-After"] == "1800"
    assert res.json()["error"] == "ASPSP_RATE_LIMIT_EXCEEDED"

  async def test_delete_sessions_id_revokes_the_ledger_row_after_the_upstream_delete(self, h: Harness, proxy: Any) -> None:
    h.ledger["find_by_handle"].return_value = {"id": "l3"}
    h.fetch_queue.append(httpx.Response(204))
    res = await proxy("DELETE", "/sessions/sess-z")
    assert res.status_code == 204
    assert h.ledger["revoke_by_handle"].call_args.args[1] == {"keyId": "key-1", "service": "bank", "handle": "sess-z"}

  async def test_delete_sessions_id_keeps_the_ledger_row_on_a_transient_upstream_error(self, h: Harness, proxy: Any) -> None:
    h.ledger["find_by_handle"].return_value = {"id": "l4"}
    h.fetch_queue.append(httpx.Response(502, content=b"upstream boom"))
    res = await proxy("DELETE", "/sessions/sess-w")
    assert res.status_code == 502
    h.ledger["revoke_by_handle"].assert_not_called()

  async def test_rejects_a_non_https_eb_base_url_before_sending_the_jwt(self, h: Harness, proxy: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENABLE_BANKING_API_URL", "http://api.enablebanking.com")
    h.ledger["find_by_handle"].return_value = {"id": "l5"}
    with pytest.raises(RuntimeError, match="must be https"):
      await proxy("GET", "/aspsps")
    assert h.fetch_calls == []

  async def test_returns_429_with_retry_after_when_the_global_budget_is_exhausted(self, h: Harness, proxy: Any) -> None:
    h.budget.return_value = {"ok": False, "scope": "minute", "retryAfterSec": 60}
    res = await proxy("GET", "/aspsps")
    assert res.status_code == 429
    assert res.headers["Retry-After"] == "60"
    assert h.fetch_calls == []
