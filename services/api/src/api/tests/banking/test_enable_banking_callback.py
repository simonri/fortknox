"""Port of src/app/api/extensions/enable-banking/callback/__tests__/route.test.ts (38): GET
/extensions/enable-banking/callback.

As in the TS, the configuration reader and finalizer, the session exchange, the ledger resolver, the cross-company
lookup, the session fan-out, the supersession finish, the session revocation and the brand lookup are replaced, and
the event bus is spied. The pending connection is a real bank_connections row (the TS's queued `from()` answer);
"no direct writes" is that row unchanged. The connector-state signer is mcp's (a stub here), faked with the TS
isConnectorState/verify behavior.
"""

import json
import re
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.cash_accounts import configuration
from api.cash_accounts import service as cash_accounts_service
from api.cash_accounts.manage import CashAccountRpcError
from api.common.route_context import request_user
from api.companies import trusted_origin
from api.companies.branding import BrandLookup
from api.events.bus import event_bus
from api.mcp import service as connect
from api.models.user import User
from api.open_banking import api_client, callback, session_revocation, session_sharing, supersede
from api.open_banking.session_sharing import CrossCompanyAccountContext, ForeignIbanClaim
from api.settings import settings
from api.tests.ledger.owner_fakes import fake_if_stubbed
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

IBAN = "SE0000000000000000000001"
EXPIRES = "2027-12-31T00:00:00Z"
ACCOUNT = {"uid": "a", "currency": "SEK", "account_id": {"iban": IBAN}, "name": "Bank"}
NO_PENDING = "[enable-banking] No pending connection for oauth_state"
CALLBACK_ERROR = "[enable-banking] Callback error"
CONNECTOR_STATE = "ck1.signed-for-instance.sig"


class Harness:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = str(company)
    self.user = str(user.id)
    self.connection_id = ""
    self.pending: dict[str, Any] | None = None
    self.prior: list[dict[str, Any]] = []
    self.cash_rows: list[dict[str, Any]] = []
    self.cash_error: Exception | None = None
    self.order: list[str] = []
    self.calls: dict[str, list[Any]] = {k: [] for k in ("read", "create", "resolve", "cross", "finalize", "fan_out", "finish", "revoke", "initiator")}
    self.emitted: list[Any] = []
    self.emit_error: Exception | None = None
    self.read_error: Exception | None = None
    self.create_result: Any = {"session_id": "new-session", "accounts": [ACCOUNT], "access": {"valid_until": EXPIRES}}
    self.create_hook: Callable[[], Any] | None = None
    self.resolve_impl: Callable[[dict[str, Any]], Any] = self._default_resolve
    self.cross_result: Any = CrossCompanyAccountContext()
    self.finalize_result: Any = None
    self.finalize_error: Exception | None = None
    self.fan_out_error: Exception | None = None
    self.revoke_error: Exception | None = None

    async def read(_s: Any, company: Any, user_id: Any, connection: Any, state: Any) -> Any:
      self.order.append("read")
      self.calls["read"].append((company, user_id, connection, state))
      if self.read_error:
        raise self.read_error
      assert self.pending is not None
      return {"token": "token-before-exchange", "connection": {**self.pending, "accounts_data": self.prior}}

    async def create_session(code: str, connector_state: str | None = None) -> Any:
      self.order.append("create")
      self.calls["create"].append((code, connector_state))
      if self.create_hook:
        await self.create_hook()
      if isinstance(self.create_result, Exception):
        raise self.create_result
      return json.loads(json.dumps(self.create_result))

    async def resolve(_s: Any, company: Any, user_id: Any, input_: dict[str, Any]) -> Any:
      self.calls["resolve"].append((company, user_id, input_))
      return await self.resolve_impl(input_)

    async def cross(*args: Any) -> Any:
      self.calls["cross"].append(args)
      return self.cross_result

    async def finalize(_s: Any, input_: dict[str, Any]) -> Any:
      self.order.append("finalize")
      self.calls["finalize"].append(json.loads(json.dumps(input_)))
      if self.finalize_error:
        raise self.finalize_error
      if self.finalize_result is not None:
        return self.finalize_result
      return {
        "connection": self.row_connection(),
        "accounts": input_["accounts"],
        "old_session_id": (self.pending or {}).get("session_id"),
        "superseded": [],
      }

    async def fan_out(_s: Any, input_: dict[str, Any]) -> Any:
      self.order.append("fan_out")
      self.calls["fan_out"].append(input_)
      if self.fan_out_error:
        raise self.fan_out_error
      return {"movedCount": 0}

    async def finish(_s: Any, input_: dict[str, Any], superseded: Any) -> None:
      self.order.append("finish")
      self.calls["finish"].append((input_, superseded))

    async def revoke(_s: Any, session_id: str) -> Any:
      self.calls["revoke"].append(session_id)
      if self.revoke_error:
        raise self.revoke_error
      return {"revoked": True}

    async def mirrors(_s: Any, company: Any, connection: Any) -> Any:
      if self.cash_error:
        raise self.cash_error
      return [dict(r) for r in self.cash_rows]

    async def emit(ev: Any, *, session: Any) -> None:
      self.emitted.append(ev)
      if self.emit_error:
        raise self.emit_error

    async def brand(host: str, *, session: Any = None) -> BrandLookup:
      return BrandLookup(brand=SimpleNamespace(domain=host) if host == "books.partner.example" else None, lookup_failed=False)

    original_initiator = callback.oauth_flow_binding.require_flow_initiator

    async def initiator(*args: Any, **kwargs: Any) -> Any:
      self.calls["initiator"].append(args)
      return await original_initiator(*args, **kwargs)

    monkeypatch.setattr(configuration, "read_bank_callback_configuration", read)
    monkeypatch.setattr(configuration, "finalize_bank_callback", finalize)
    monkeypatch.setattr(api_client, "create_session", create_session)
    monkeypatch.setattr(cash_accounts_service, "resolve_psd2_ledger_account", resolve)
    monkeypatch.setattr(session_sharing, "fetch_cross_company_account_context", cross)
    monkeypatch.setattr(session_sharing, "fan_out_session_renewal", fan_out)
    monkeypatch.setattr(supersede, "finish_bank_supersession", finish)
    monkeypatch.setattr(session_revocation, "revoke_unused_session", revoke)
    monkeypatch.setattr(callback, "read_connection_mirrors", mirrors)
    monkeypatch.setattr(event_bus, "emit", emit)
    monkeypatch.setattr(trusted_origin, "resolve_brand_result_by_host", brand)
    monkeypatch.setattr(callback.oauth_flow_binding, "require_flow_initiator", initiator)
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://localhost:3000")
    fake_if_stubbed(monkeypatch, connect, "is_connector_state", lambda s: isinstance(s, str) and s.startswith("ck1."))
    fake_if_stubbed(
      monkeypatch,
      connect,
      "verify_connector_state",
      lambda token: (
        {
          "ok": True,
          "payload": {
            "kid": "key-1",
            "svc": "bank",
            "ret": "https://instance.example.se/api/extensions/enable-banking/callback",
            "st": "instance-state",
            "cref": "company-ref",
            "iat": 0,
          },
        }
        if token == CONNECTOR_STATE
        else {"ok": False, "reason": "bad_signature"}
      ),
    )

  async def _default_resolve(self, input_: dict[str, Any]) -> Any:
    ledger = next((ledger for ledger in ("1930", "1931", "1932") if ledger not in input_["exclude"]), None)
    return {"ledgerAccount": ledger, "reuseCashAccountId": None} if ledger else None

  def row_connection(self) -> dict[str, Any]:
    return {"id": self.connection_id, "company_id": self.company, "user_id": self.user, "bank_name": "TestBank"}

  async def insert_pending(self, **columns: Any) -> None:
    values = {
      "user_id": self.user,
      "company_id": self.company,
      "bank_name": "TestBank",
      "status": "pending",
      "oauth_state": "valid-state",
      "session_id": None,
      "accounts_data": None,
      "oauth_origin": None,
      **columns,
    }
    params = {**values, "accounts_data": json.dumps(values["accounts_data"]) if values["accounts_data"] is not None else None}
    self.connection_id = str(
      (
        await self.session.execute(
          text("""INSERT INTO bank_connections (user_id, company_id, bank_name, status, oauth_state, session_id, accounts_data, oauth_origin)
                  VALUES (:user_id, :company_id, :bank_name, :status, :oauth_state, :session_id, CAST(:accounts_data AS jsonb), :oauth_origin) RETURNING id"""),
          params,
        )
      ).scalar_one()
    )
    self.pending = {
      "id": self.connection_id,
      "user_id": self.user,
      "company_id": self.company,
      "bank_name": "TestBank",
      "status": values["status"],
      "session_id": values["session_id"],
      "accounts_data": values["accounts_data"],
    }

  async def update_pending(self, **columns: Any) -> None:
    assert self.pending is not None
    for key, value in columns.items():
      cast = "CAST(:v AS jsonb)" if key == "accounts_data" else ":v"
      await self.session.execute(
        text(f"UPDATE bank_connections SET {key} = {cast} WHERE id = :id"),
        {"v": json.dumps(value) if key == "accounts_data" else value, "id": self.connection_id},
      )
      if key in self.pending:
        self.pending[key] = value

  async def reconnect(self, accounts: list[dict[str, Any]]) -> None:
    self.prior = accounts
    await self.update_pending(status="expired", session_id="old-session", accounts_data=accounts)

  async def row(self) -> dict[str, Any] | None:
    found = (
      (
        await self.session.execute(
          text("SELECT status, oauth_state, error_message, session_id FROM bank_connections WHERE id = :id"), {"id": self.connection_id}
        )
      )
      .mappings()
      .first()
    )
    return dict(found) if found else None

  def plan(self) -> dict[str, Any]:
    return self.calls["finalize"][0]

  def emitted_types(self) -> list[str]:
    return [e.type for e in self.emitted]


@pytest_asyncio.fixture
async def h(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Harness:
  harness = Harness(monkeypatch, session, company, user)
  await harness.insert_pending()
  return harness


async def complete(client: httpx.AsyncClient, params: dict[str, str] | None = None, headers: dict[str, str] | None = None) -> tuple[httpx.Response, str]:
  res = await client.get(
    "/extensions/enable-banking/callback", params=params if params is not None else {"code": "auth-code", "state": "valid-state"}, headers=headers
  )
  return res, res.text


def location(res: httpx.Response) -> str:
  return res.headers.get("location") or ""


def levels_of(logs: Any, event: str) -> list[str]:
  return [entry["log_level"] for entry in logs if entry["event"] == event]


def route_errors(logs: Any) -> list[Any]:
  """The callback's own error lines (the session-timeout middleware logs one of its own: the test env has no secret)."""
  return [entry for entry in logs if entry["log_level"] == "error" and entry["event"].startswith("[enable-banking]")]


def query_of(url: str) -> dict[str, str]:
  return {k: v[0] for k, v in parse_qs(urlsplit(url).query, keep_blank_values=True).items()}


class TestAuthenticationAndRedirects:
  @pytest.mark.parametrize(
    "params", [{"state": "valid-state"}, {"code": "auth-code"}, {"code": "short", "state": "valid-state"}, {"code": "auth-code\n", "state": "valid-state"}]
  )
  async def test_refuses_malformed_parameters(self, h: Harness, client: httpx.AsyncClient, params: dict[str, str]) -> None:
    before = await h.row()
    res, _ = await complete(client, params)
    assert res.status_code == 307
    assert "bank_error=" in location(res)
    assert await h.row() == before
    assert h.calls["read"] == []
    assert h.calls["create"] == []

  async def test_rejects_an_unknown_state_without_consulting_the_user_or_exchanging_the_code(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.session.execute(text("DELETE FROM bank_connections WHERE id = :id"), {"id": h.connection_id})
    with capture_logs() as logs:
      res, _ = await complete(client)
    assert "Starta bankkopplingen på nytt" in query_of(location(res))["bank_error"]
    assert h.calls["initiator"] == []
    assert h.calls["create"] == []
    # An old tab or a callback that already ran: the person's outcome, not ours.
    assert levels_of(logs, NO_PENDING) == ["warning"]
    assert route_errors(logs) == []

  async def test_keeps_a_failed_state_lookup_at_error_level(self, h: Harness, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    real_text = callback.text
    monkeypatch.setattr(callback, "text", lambda sql: real_text(sql.replace("FROM bank_connections", "FROM no_such_bank_connections")))
    with capture_logs() as logs:
      res, _ = await complete(client)
    assert "bank_error=" in location(res)
    assert levels_of(logs, NO_PENDING) == ["error"]

  async def test_logs_a_named_pt409_finalize_refusal_at_warn_and_any_other_finalize_failure_at_error(self, h: Harness, client: httpx.AsyncClient) -> None:
    h.finalize_error = CashAccountRpcError("BANK_CALLBACK_MIRROR_CLAIMED", "PT409")
    with capture_logs() as logs:
      await complete(client)
    assert [(e["log_level"], e["message"]) for e in logs if e["event"] == CALLBACK_ERROR] == [("warning", "BANK_CALLBACK_MIRROR_CLAIMED")]
    await h.insert_pending()
    h.finalize_error = CashAccountRpcError("canceling statement due to statement timeout", "57014")
    with capture_logs() as logs:
      await complete(client)
    assert [(e["log_level"], e["message"]) for e in logs if e["event"] == CALLBACK_ERROR] == [("error", "canceling statement due to statement timeout")]

  async def test_refuses_a_different_initiator_without_changing_the_row(self, h: Harness, other_client: httpx.AsyncClient) -> None:
    before = await h.row()
    res, _ = await complete(other_client)
    assert "annat användarkonto" in query_of(location(res))["bank_error"]
    assert h.calls["read"] == []
    assert h.calls["create"] == []
    assert await h.row() == before

  @pytest.mark.parametrize("origin", [None, "https://books.partner.example", "https://unregistered.example"])
  async def test_returns_anonymous_users_to_the_trusted_initiating_origin(
    self, h: Harness, client: httpx.AsyncClient, app: FastAPI, origin: str | None
  ) -> None:
    await h.update_pending(oauth_origin=origin)
    app.dependency_overrides[request_user] = lambda: None
    try:
      res, _ = await complete(client)
    finally:
      from api.tests.fixtures.base import _fake_verify_token

      app.dependency_overrides[request_user] = _fake_verify_token
    url = urlsplit(location(res))
    assert f"{url.scheme}://{url.netloc}" == (origin if origin == "https://books.partner.example" else "http://localhost:3000")
    assert url.path == "/login"
    assert "state=valid-state" in query_of(location(res))["next"]
    assert h.calls["read"] == []
    assert h.calls["create"] == []

  async def test_finalizes_an_authenticated_callback_on_the_trusted_brand_origin(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.update_pending(oauth_origin="https://books.partner.example")
    _, body = await complete(client)
    assert f"https://books.partner.example/settings/banking?select_accounts={h.connection_id}" in body

  async def test_keeps_a_signed_hosted_connector_bounce_separate_from_local_finalization(self, h: Harness, client: httpx.AsyncClient) -> None:
    res, _ = await complete(client, {"code": "auth-code", "state": CONNECTOR_STATE})
    url = urlsplit(location(res))
    assert f"{url.scheme}://{url.netloc}" == "https://instance.example.se"
    assert query_of(location(res))["state"] == "instance-state"
    assert query_of(location(res))["connector_state"] == CONNECTOR_STATE
    assert h.calls["read"] == []
    assert h.calls["initiator"] == []

  @pytest.mark.parametrize("connector", [None, "signed-connector-state"])
  async def test_passes_connector_state_into_the_exchange_after_reading_current_configuration(
    self, h: Harness, client: httpx.AsyncClient, connector: str | None
  ) -> None:
    await complete(client, {"code": "auth-code", "state": "valid-state", **({"connector_state": connector} if connector else {})})
    assert h.calls["create"] == [("auth-code", connector)]
    assert h.calls["read"] == [(h.company, h.user, h.connection_id, "valid-state")]
    assert h.order.index("read") < h.order.index("create")


class TestWebHopJsonAnswers:
  """Not ported from the TS: the web app's /extensions/enable-banking/callback calls this route with the bearer and
  `Accept: application/json`, and each 307 or finished finalize answers {"redirect": url} instead."""

  JSON = {"Accept": "application/json"}

  async def test_answers_a_refusal_redirect_as_json(self, h: Harness, client: httpx.AsyncClient) -> None:
    res, _ = await complete(client, {"state": "valid-state"}, headers=self.JSON)
    assert res.status_code == 200
    assert "bank_error=" in res.json()["redirect"]

  async def test_answers_the_finished_finalize_with_the_page_target(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.update_pending(oauth_origin="https://books.partner.example")
    res, _ = await complete(client, headers=self.JSON)
    assert res.status_code == 200
    assert res.json() == {"redirect": f"https://books.partner.example/settings/banking?select_accounts={h.connection_id}"}

  async def test_answers_the_login_bounce_as_json_with_the_callback_as_next(self, h: Harness, client: httpx.AsyncClient, app: FastAPI) -> None:
    app.dependency_overrides[request_user] = lambda: None
    try:
      res, _ = await complete(client, headers=self.JSON)
    finally:
      from api.tests.fixtures.base import _fake_verify_token

      app.dependency_overrides[request_user] = _fake_verify_token
    url = urlsplit(res.json()["redirect"])
    assert url.path == "/login"
    assert query_of(res.json()["redirect"])["next"].startswith("/extensions/enable-banking/callback?")
    assert h.calls["create"] == []


class TestOneCallbackTransaction:
  async def test_streams_a_private_progress_page_and_finalizes_every_mirror_without_direct_writes(self, h: Harness, client: httpx.AsyncClient) -> None:
    h.create_result = {
      "session_id": "new-session",
      "access": {"valid_until": EXPIRES},
      "accounts": [ACCOUNT, {**ACCOUNT, "uid": "b", "account_id": {"iban": "SE0002"}}],
    }
    before = await h.row()
    res, body = await complete(client)
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    assert res.headers["x-accel-buffering"] == "no"
    nonce = re.search(r"script-src [^;]*'nonce-([^']+)'", res.headers["content-security-policy"])
    assert nonce
    assert body.count(f'<script nonce="{nonce.group(1)}">') == 2
    assert f"select_accounts={h.connection_id}" in body
    assert len(h.calls["finalize"]) == 1
    plan = h.plan()
    assert {k: plan[k] for k in ("companyId", "userId", "connectionId", "oauthState", "expectedToken", "sessionId")} == {
      "companyId": h.company,
      "userId": h.user,
      "connectionId": h.connection_id,
      "oauthState": "valid-state",
      "expectedToken": "token-before-exchange",
      "sessionId": "new-session",
    }
    assert [{k: m[k] for k in ("uid", "ledger_account")} for m in plan["mirrors"]] == [
      {"uid": "a", "ledger_account": "1930"},
      {"uid": "b", "ledger_account": "1931"},
    ]
    assert await h.row() == before
    assert all(call[2]["prepareOnly"] is True for call in h.calls["resolve"])
    # Each account is placed knowing the whole consent: the seeded row goes to the one its details name (crm#1498).
    assert all([a["uid"] for a in call[2]["consent"]] == ["a", "b"] for call in h.calls["resolve"])
    assert "bank_connection.consent_granted" in h.emitted_types()

  async def test_stamps_the_proxys_nonce_so_the_finalize_page_runs_under_the_proxys_csp_header_too(self, h: Harness, client: httpx.AsyncClient) -> None:
    # ProxyCspMiddleware is the proxy here: it overwrites a client-sent x-nonce with its own per-request nonce,
    # forwards that nonce to the route and puts its policy on the response. Both inline scripts carry it.
    client_nonce = "cHJveHktbm9uY2UtMTIzNDU2Nzg="
    res, body = await complete(client, headers={"x-nonce": client_nonce})
    proxy_nonce = re.search(r"script-src [^;]*'nonce-([^']+)'", res.headers["content-security-policy"])
    assert proxy_nonce
    assert proxy_nonce.group(1) != client_nonce
    assert body.count(f'<script nonce="{proxy_nonce.group(1)}">') == 2
    assert not re.search(r"<script(?![^>]*nonce=)", body)

  async def test_accepts_an_empty_bank_response_and_leaves_the_picker_to_report_it(self, h: Harness, client: httpx.AsyncClient) -> None:
    h.create_result = {"session_id": "new-session", "access": {"valid_until": EXPIRES}, "accounts": []}
    _, body = await complete(client)
    assert "select_accounts=" in body
    assert h.plan()["mirrors"] == []

  async def test_uses_fresh_snapshot_choices_rather_than_the_first_get_lookup(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.update_pending(accounts_data=[{"uid": "a", "currency": "SEK", "enabled": True}])
    h.prior = [{"uid": "a", "currency": "SEK", "enabled": False, "dedup_scope": "current-scope"}]
    await complete(client)
    assert h.plan()["accounts"][0]["enabled"] is False
    assert h.plan()["accounts"][0]["dedup_scope"] == "current-scope"

  async def test_does_not_exchange_a_code_whose_attempt_already_changed(self, h: Harness, client: httpx.AsyncClient) -> None:
    h.read_error = CashAccountRpcError("BANK_CALLBACK_CHANGED", "PT409")
    _, body = await complete(client)
    assert "bank_error=" in body
    assert h.calls["create"] == []
    assert h.calls["finalize"] == []
    assert h.calls["revoke"] == []

  @pytest.mark.parametrize("failure", ["mirror-read", "allocation-error", "allocation-empty", "transaction"])
  async def test_fails_the_entire_attempt_without_success_or_old_consent_cleanup(self, h: Harness, client: httpx.AsyncClient, failure: str) -> None:
    await h.reconnect([{"uid": "old", "currency": "SEK", "iban": IBAN}])
    if failure == "mirror-read":
      h.cash_error = CashAccountRpcError("read failed", "PT409")
    if failure == "allocation-error":

      async def boom(_: Any) -> Any:
        raise RuntimeError("allocation failed")

      h.resolve_impl = boom
    if failure == "allocation-empty":

      async def empty(_: Any) -> Any:
        return None

      h.resolve_impl = empty
    if failure == "transaction":
      h.finalize_error = CashAccountRpcError("BANK_CALLBACK_CHANGED", "PT409")
    _, body = await complete(client)
    assert "bank_error=" in body
    assert h.calls["fan_out"] == []
    assert h.calls["finish"] == []
    assert h.calls["revoke"] == ["new-session"]
    assert "bank_connection.consent_granted" not in h.emitted_types()
    assert "bank_connection.finalize_failed" in h.emitted_types()
    # The cleanup is scoped to this attempt: the reconnect row is kept and marked as failed.
    assert await h.row() == {"status": "error", "oauth_state": None, "error_message": callback.FINALIZE_FAILED_MESSAGE, "session_id": "old-session"}

  @pytest.mark.parametrize("status", ["pending", "expired"])
  async def test_scopes_provider_failure_cleanup_to_the_exact_attempt(self, h: Harness, client: httpx.AsyncClient, status: str) -> None:
    await h.update_pending(status=status)
    h.create_result = RuntimeError("Provider refused exchange")
    _, body = await complete(client)
    assert "bank_error=" in body
    row = await h.row()
    if status == "pending":
      assert row is None
    else:
      assert row is not None
      assert (row["status"], row["oauth_state"]) == ("error", None)
    assert h.calls["revoke"] == []

  @pytest.mark.parametrize(("status", "change"), [("pending", "oauth_state"), ("expired", "oauth_state"), ("pending", "status"), ("expired", "status")])
  async def test_provider_failure_cleanup_leaves_a_row_whose_attempt_moved_on(self, h: Harness, client: httpx.AsyncClient, status: str, change: str) -> None:
    """The cleanup's oauth_state and status predicates: a row whose attempt changed during the exchange is left alone."""
    await h.update_pending(status=status)

    async def moved_on() -> None:
      if change == "oauth_state":
        await h.session.execute(text("UPDATE bank_connections SET oauth_state = 'newer-attempt' WHERE id = :id"), {"id": h.connection_id})
      else:
        await h.session.execute(text("UPDATE bank_connections SET status = 'active', session_id = 'live' WHERE id = :id"), {"id": h.connection_id})

    h.create_hook = moved_on
    h.create_result = RuntimeError("Provider refused exchange")
    before_cleanup: dict[str, Any] = {}

    _, body = await complete(client)
    assert "bank_error=" in body
    row = await h.row()
    assert row is not None
    before_cleanup = {"status": "active" if change == "status" else status, "oauth_state": "newer-attempt" if change == "oauth_state" else "valid-state"}
    assert {"status": row["status"], "oauth_state": row["oauth_state"]} == before_cleanup
    assert row["error_message"] is None

  async def test_uses_the_committed_receipt_for_fan_out_and_defers_all_external_effects_until_commit(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect([{"uid": "old", "currency": "SEK", "iban": IBAN}])
    committed = [{"uid": "a", "currency": "SEK", "iban": IBAN, "dedup_scope": "donor-scope"}]
    h.finalize_result = {
      "connection": h.row_connection(),
      "accounts": committed,
      "old_session_id": "receipt-old",
      "superseded": [{"id": "sibling", "session_id": "donor-session"}],
    }
    await complete(client)
    assert any(c["oldSessionId"] == "receipt-old" and c["sessionAccounts"] == committed for c in h.calls["fan_out"])
    assert h.calls["finish"][0][0]["newSessionId"] == "new-session"
    assert h.calls["finish"][0][1] == [{"id": "sibling", "session_id": "donor-session"}]
    assert h.order.index("finalize") < h.order.index("fan_out") < h.order.index("finish")
    assert h.calls["revoke"] == ["receipt-old"]

  async def test_renews_sharers_of_every_superseded_consent_once_including_a_fresh_bank_list_connect(self, h: Harness, client: httpx.AsyncClient) -> None:
    h.finalize_result = {
      "connection": h.row_connection(),
      "accounts": [],
      "old_session_id": None,
      "superseded": [{"id": "a", "session_id": "donor-session"}, {"id": "b", "session_id": "donor-session"}, {"id": "c", "session_id": "new-session"}],
    }
    await complete(client)
    assert [c["oldSessionId"] for c in h.calls["fan_out"]] == ["donor-session"]
    assert h.order.index("fan_out") < h.order.index("finish")

  async def test_keeps_a_committed_callback_successful_if_fan_out_old_cleanup_or_audit_emission_fails(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect([{"uid": "a", "currency": "SEK", "iban": IBAN}])
    before = await h.row()
    h.fan_out_error = RuntimeError("Sibling busy")
    h.revoke_error = RuntimeError("Cleanup unavailable")
    h.emit_error = RuntimeError("Audit unavailable")
    _, body = await complete(client)
    assert "select_accounts=" in body
    assert h.calls["revoke"] == ["old-session"]
    assert await h.row() == before


class TestAccountIdentityAndStandingChoices:
  @pytest.mark.parametrize("matching", ["uid", "iban"])
  async def test_retains_deselection_and_explicit_dedup_scope(self, h: Harness, client: httpx.AsyncClient, matching: str) -> None:
    await h.reconnect([{"uid": "a" if matching == "uid" else "old", "currency": "SEK", "iban": IBAN, "enabled": False, "dedup_scope": "pinned"}])
    await complete(client)
    assert (h.plan()["accounts"][0]["enabled"], h.plan()["accounts"][0]["dedup_scope"]) == (False, "pinned")

  async def test_keeps_multi_currency_pockets_with_the_same_iban_separate(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect(
      [
        {"uid": "old-eur", "currency": "EUR", "iban": IBAN, "enabled": False, "dedup_scope": "eur-scope"},
        {"uid": "old-sek", "currency": "SEK", "iban": IBAN, "enabled": True, "dedup_scope": "sek-scope"},
      ]
    )
    await complete(client)
    assert (h.plan()["accounts"][0]["enabled"], h.plan()["accounts"][0]["dedup_scope"]) == (True, "sek-scope")

  async def test_matches_a_uid_permutation_by_physical_identity_and_reuses_the_correct_cash_ids(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect(
      [{"uid": "a", "currency": "SEK", "iban": "SE0002", "dedup_scope": "second"}, {"uid": "b", "currency": "SEK", "iban": IBAN, "dedup_scope": "first"}]
    )
    h.cash_rows = [
      {"id": "cash-a", "external_uid": "a", "ledger_account": "1931", "currency": "SEK", "iban": "SE0002"},
      {"id": "cash-b", "external_uid": "b", "ledger_account": "1930", "currency": "SEK", "iban": IBAN},
    ]
    h.create_result = {
      "session_id": "new-session",
      "access": {"valid_until": EXPIRES},
      "accounts": [ACCOUNT, {**ACCOUNT, "uid": "b", "account_id": {"iban": "SE0002"}}],
    }
    await complete(client)
    assert h.plan()["mirrors"] == [
      {"uid": "a", "ledger_account": "1930", "reuse_cash_account_id": "cash-b"},
      {"uid": "b", "ledger_account": "1931", "reuse_cash_account_id": "cash-a"},
    ]
    assert [a["dedup_scope"] for a in h.plan()["accounts"]] == ["first", "second"]
    assert h.calls["resolve"] == []

  async def test_does_not_trust_a_mirrored_uid_when_its_iban_now_names_another_account(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect([{"uid": "a", "currency": "SEK", "iban": "SE0002"}])
    h.cash_rows = [{"id": "wrong-cash", "external_uid": "a", "ledger_account": "1935", "currency": "SEK", "iban": "SE0002"}]
    await complete(client)
    assert h.calls["resolve"] != []
    assert h.plan()["mirrors"][0]["reuse_cash_account_id"] is None

  async def test_preserves_an_own_custom_ledger_without_allocation(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect([{"uid": "a", "currency": "SEK", "iban": IBAN}])
    h.cash_rows = [{"id": "cash", "external_uid": "a", "ledger_account": "1935", "currency": "SEK", "iban": IBAN}]
    await complete(client)
    assert h.plan()["mirrors"] == [{"uid": "a", "ledger_account": "1935", "reuse_cash_account_id": "cash"}]
    assert h.calls["resolve"] == []

  async def test_reuses_an_iban_mapping_even_when_its_prior_uid_is_retired(self, h: Harness, client: httpx.AsyncClient) -> None:
    h.cash_rows = [{"id": "cash", "external_uid": "retired", "ledger_account": "1935", "currency": "SEK", "iban": IBAN}]

    async def by_iban(input_: dict[str, Any]) -> Any:
      assert "1935" not in input_["exclude"]
      return {"ledgerAccount": "1935", "reuseCashAccountId": "cash", "source": "iban"}

    h.resolve_impl = by_iban
    await complete(client)
    assert {k: h.plan()["mirrors"][0][k] for k in ("ledger_account", "reuse_cash_account_id")} == {"ledger_account": "1935", "reuse_cash_account_id": "cash"}

  async def test_carries_a_unique_no_iban_pair_and_rekeys_its_existing_disabled_mirror_card(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect([{"uid": "old-card", "name": "BOKIO_Debit_Business", "currency": "SEK", "enabled": False, "dedup_scope": "legacy-card"}])
    h.cash_rows = [{"id": "cash", "external_uid": "old-card", "ledger_account": "1935", "currency": "SEK", "iban": None}]
    h.create_result = {
      "session_id": "new-session",
      "access": {"valid_until": EXPIRES},
      "accounts": [{"uid": "new-card", "name": "BOKIO_Debit_Business", "currency": "SEK"}],
    }
    await complete(client)
    plan = h.plan()
    assert plan["noIbanPairs"] == {"new-card": "old-card"}
    assert (plan["accounts"][0]["enabled"], plan["accounts"][0]["dedup_scope"]) == (False, "legacy-card")
    assert (plan["mirrors"][0]["uid"], plan["mirrors"][0]["reuse_cash_account_id"]) == ("new-card", "cash")
    # "Is a card account" is derived from name + no IBAN + no BBAN, never stored.
    assert "mirror_card_account" not in plan["accounts"][0]

  @pytest.mark.parametrize("kind", ["two-prior", "two-new", "prior-iban"])
  async def test_does_not_guess_a_no_iban_pair(self, h: Harness, client: httpx.AsyncClient, kind: str) -> None:
    await h.reconnect(
      [
        {"uid": "old", "currency": "SEK", **({"iban": IBAN} if kind == "prior-iban" else {})},
        *([{"uid": "old-2", "currency": "SEK"}] if kind == "two-prior" else []),
      ]
    )
    h.create_result = {
      "session_id": "new-session",
      "access": {"valid_until": EXPIRES},
      "accounts": [{"uid": "new", "currency": "SEK"}, *([{"uid": "new-2", "currency": "SEK"}] if kind == "two-new" else [])],
    }
    await complete(client)
    assert h.plan()["noIbanPairs"] == {}
    assert h.plan()["accounts"][0]["dedup_scope"] == "new"

  async def test_refuses_ambiguous_iban_matches_before_any_transaction(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect([{"uid": "old-1", "iban": IBAN, "currency": "SEK"}, {"uid": "old-2", "iban": IBAN, "currency": "SEK"}])
    _, body = await complete(client)
    assert "bank_error=" in body
    assert h.calls["finalize"] == []


class TestUnknownProviderCurrency:
  @pytest.mark.parametrize("currency", ["XXX", "xxx", "", None])
  async def test_stores_and_mirrors_a_new_account_reported_without_a_currency_under_sek(
    self, h: Harness, client: httpx.AsyncClient, currency: str | None
  ) -> None:
    reported = {k: v for k, v in {**ACCOUNT, "currency": currency}.items() if v is not None}
    h.create_result = {"session_id": "new-session", "access": {"valid_until": EXPIRES}, "accounts": [reported]}
    await complete(client)
    assert h.plan()["accounts"][0]["currency"] == "SEK"
    assert h.plan()["mirrors"] == [{"uid": "a", "ledger_account": "1930", "reuse_cash_account_id": None}]
    company, user_id, input_ = h.calls["resolve"][0]
    assert (company, user_id, input_["currency"]) == (h.company, h.user, "SEK")

  @pytest.mark.parametrize("matching", ["uid", "iban"])
  async def test_keeps_the_currency_the_account_is_already_stored_under(self, h: Harness, client: httpx.AsyncClient, matching: str) -> None:
    await h.reconnect([{"uid": "a" if matching == "uid" else "old", "currency": "EUR", "iban": IBAN, "enabled": False, "dedup_scope": "eur-scope"}])
    h.create_result = {"session_id": "new-session", "access": {"valid_until": EXPIRES}, "accounts": [{**ACCOUNT, "currency": "XXX"}]}
    await complete(client)
    account = h.plan()["accounts"][0]
    assert (account["currency"], account["enabled"], account["dedup_scope"]) == ("EUR", False, "eur-scope")

  async def test_meets_a_no_iban_account_stored_as_xxx_before_the_fix_instead_of_rekeying_its_history(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect([{"uid": "old-card", "name": "PayPal", "currency": "XXX", "enabled": True, "dedup_scope": "legacy-card"}])
    h.cash_rows = [{"id": "cash", "external_uid": "old-card", "ledger_account": "1940", "currency": "XXX", "iban": None}]
    h.create_result = {"session_id": "new-session", "access": {"valid_until": EXPIRES}, "accounts": [{"uid": "new-card", "name": "PayPal", "currency": "XXX"}]}
    await complete(client)
    plan = h.plan()
    assert plan["noIbanPairs"] == {"new-card": "old-card"}
    assert (plan["accounts"][0]["currency"], plan["accounts"][0]["dedup_scope"]) == ("SEK", "legacy-card")
    assert plan["mirrors"] == [{"uid": "new-card", "ledger_account": "1940", "reuse_cash_account_id": "cash"}]
    assert h.calls["resolve"] == []


class TestCrossCompanyAndMirrorCardDefaults:
  @pytest.mark.parametrize("reason", ["claimed", "deselected", "lookup-failed", "mirror-card"])
  async def test_disables_new_accounts_without_allocating_or_mirroring(self, h: Harness, client: httpx.AsyncClient, reason: str) -> None:
    if reason == "lookup-failed":
      h.cross_result = None
    if reason == "claimed":
      h.cross_result = CrossCompanyAccountContext(claims={IBAN: ForeignIbanClaim("other", "Other company")})
    if reason == "deselected":
      h.cross_result = CrossCompanyAccountContext(deselected_ibans={IBAN})
    if reason == "mirror-card":
      h.create_result = {
        "session_id": "new-session",
        "access": {"valid_until": EXPIRES},
        "accounts": [{"uid": "a", "currency": "SEK", "name": "BOKIO_Debit_Business"}],
      }
    await complete(client)
    account = h.plan()["accounts"][0]
    assert account["enabled"] is False
    assert h.plan()["mirrors"] == []
    assert h.calls["resolve"] == []
    if reason == "claimed":
      assert (account["claimed_by_company_id"], account["claimed_by_company_name"]) == ("other", "Other company")
    if reason == "deselected":
      assert account["deselected_elsewhere"] is True
    if reason == "mirror-card":
      assert "mirror_card_account" not in account

  @pytest.mark.parametrize("enabled", [True, False])
  async def test_preserves_the_standing_choice_when_another_company_claims_the_iban(self, h: Harness, client: httpx.AsyncClient, enabled: bool) -> None:
    await h.reconnect([{"uid": "old", "iban": IBAN, "currency": "SEK", "enabled": enabled}])
    h.cross_result = CrossCompanyAccountContext(claims={IBAN: ForeignIbanClaim("other", "Other")})
    await complete(client)
    account = h.plan()["accounts"][0]
    assert account["enabled"] is enabled
    if not enabled:
      assert account["claimed_by_company_id"] == "other"
      assert h.plan()["mirrors"] == []
    else:
      assert "claimed_by_company_id" not in account

  async def test_drops_stale_claim_labels_when_no_other_company_claims_the_account(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.reconnect([{"uid": "a", "iban": IBAN, "currency": "SEK", "enabled": False, "claimed_by_company_id": "old-claim"}])
    await complete(client)
    assert "claimed_by_company_id" not in h.plan()["accounts"][0]
    assert h.plan()["accounts"][0]["enabled"] is False

  @pytest.mark.parametrize("enabled", [True, False])
  async def test_carries_a_card_accounts_standing_state_through_a_renewal(self, h: Harness, client: httpx.AsyncClient, enabled: bool) -> None:
    await h.reconnect([{"uid": "a", "currency": "SEK", "enabled": enabled}])
    h.create_result = {
      "session_id": "new-session",
      "access": {"valid_until": EXPIRES},
      "accounts": [{"uid": "a", "currency": "SEK", "name": "BOKIO_Debit_Business"}],
    }
    await complete(client)
    assert h.plan()["accounts"][0]["enabled"] is enabled
    assert len(h.plan()["mirrors"]) == (1 if enabled else 0)


class TestBankDenial:
  async def test_returns_a_translated_error_without_a_database_request_when_state_is_absent(self, h: Harness, client: httpx.AsyncClient) -> None:
    before = await h.row()
    res, _ = await complete(client, {"error": "access_denied"})
    assert "bank_error=" in location(res)
    assert await h.row() == before
    assert h.emitted == []

  @pytest.mark.parametrize("status", ["pending", "expired"])
  async def test_cleans_up_only_the_matching_oauth_attempt_and_emits_an_audit_event(self, h: Harness, client: httpx.AsyncClient, status: str) -> None:
    await h.update_pending(status=status, oauth_origin="https://books.partner.example")
    res, _ = await complete(client, {"error": "access_denied", "state": "valid-state", "error_description": "cancelled"})
    url = urlsplit(location(res))
    assert f"{url.scheme}://{url.netloc}" == "https://books.partner.example"
    params = query_of(location(res))
    assert params["bank_error_code"] == "access_denied"
    assert params["bank_error_reason"] == "cancelled"
    row = await h.row()
    if status == "pending":
      assert row is None
    else:
      assert row is not None
      assert (row["status"], row["oauth_state"]) == ("error", None)
    assert "bank_connection.consent_denied" in h.emitted_types()
    assert h.calls["create"] == []

  async def test_still_emits_and_redirects_in_detail_when_the_cleanup_write_fails(
    self, h: Harness, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Not ported from the TS: supabase-js's .delete() returned {error} without throwing, so a failed cleanup write
    still left the audit event and the detailed redirect to the initiating origin."""
    from api.open_banking import callback as callback_module

    real_text = callback_module.text
    monkeypatch.setattr(callback_module, "text", lambda sql: real_text(sql.replace("DELETE FROM bank_connections", "DELETE FROM no_such_bank_connections")))
    await h.update_pending(status="pending", oauth_origin="https://books.partner.example")
    res, _ = await complete(client, {"error": "access_denied", "state": "valid-state", "error_description": "cancelled"})
    url = urlsplit(location(res))
    assert f"{url.scheme}://{url.netloc}" == "https://books.partner.example"
    assert query_of(location(res))["bank_error_code"] == "access_denied"
    assert "bank_connection.consent_denied" in h.emitted_types()

  @pytest.mark.parametrize(
    ("error", "description", "reason"),
    [
      ("access_denied", "Invalid credentials", "invalid_credentials"),
      ("server_error", "", "provider_error"),
      ("access_denied", "Cancelled by user", "cancelled"),
    ],
  )
  async def test_logs_the_bank_answer_at_warn_level_with_its_reason_never_error(
    self, h: Harness, client: httpx.AsyncClient, error: str, description: str, reason: str
  ) -> None:
    with capture_logs() as logs:
      await complete(client, {"error": error, "state": "valid-state", **({"error_description": description} if description else {})})
    assert route_errors(logs) == []
    for line in ("[enable-banking] Bank authorization denied", "[enable-banking] Authorization denied details"):
      assert [(e["log_level"], e["reason"]) for e in logs if e["event"] == line] == [("warning", reason)]

  async def test_keeps_an_established_connection_expired_when_the_bank_reports_session_expiry(self, h: Harness, client: httpx.AsyncClient) -> None:
    await h.update_pending(status="expired")
    await complete(client, {"error": "session_expired", "state": "valid-state"})
    row = await h.row()
    assert row is not None
    assert (row["status"], row["oauth_state"]) == ("expired", None)

  async def test_leaves_a_row_in_another_status_alone(self, h: Harness, client: httpx.AsyncClient) -> None:
    """The denial lookup's status filter: an active row carrying the state is not an attempt to clean up."""
    await h.update_pending(status="active", session_id="live")
    res, _ = await complete(client, {"error": "access_denied", "state": "valid-state"})
    assert "bank_error=" in location(res)
    row = await h.row()
    assert row is not None
    assert (row["status"], row["oauth_state"]) == ("active", "valid-state")
    assert h.emitted == []
