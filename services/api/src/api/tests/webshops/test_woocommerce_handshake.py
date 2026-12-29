"""Ports of src/app/api/extensions/woocommerce/__tests__/callback.test.ts (10), return.test.ts (12) and
approver-binding.test.ts (1), through the routes, plus the helpers of lib/connect.ts and lib/probe-failure.ts the routes
call. The store's API (webshops.api.03) is a recorder; the rows are real."""

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE
from api.events.bus import event_bus
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_company
from api.tests.ledger.conftest import anonymous
from api.tests.webshops.conftest import APP, BRAND_HOST, enable, insert, insert_brand, row
from api.woocommerce import api_client, connect
from api.woocommerce.api_client import STORE_FIREWALL_CODE, UNSAFE_STORE_URL_CODE, WooCommerceApiError, WooCredentials, WooStoreInfo
from api.woocommerce.credentials import decrypt_credential
from api.woocommerce.probe_failure import classify_probe_failure
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CALLBACK = "/extensions/woocommerce/callback"
RETURN = "/extensions/woocommerce/return"
HOME = f"{APP}/import?mode=woocommerce"
CONNECTED = f"{HOME}&woocommerce_connected=true"
TABLE = "woocommerce_connections"
STORE = "https://shop.example.se"
STAGED: dict[str, Any] = {
  "consumer_key_encrypted": "enc:key",
  "consumer_secret_encrypted": "enc:secret",
  "store_name": "Testbutiken",
  "currency": "SEK",
  "prices_include_tax": True,
  "wc_version": "9.9.5",
  "key_permissions": "read",
}


class Probe:
  def __init__(self) -> None:
    self.calls: list[WooCredentials] = []
    self.error: Exception | None = None
    self.meanwhile: Any = None

  async def __call__(self, creds: WooCredentials) -> WooStoreInfo:
    self.calls.append(creds)
    if self.error is not None:
      raise self.error
    if self.meanwhile is not None:
      await self.meanwhile()
    return WooStoreInfo(name="Testbutiken", currency="SEK", prices_include_tax=True, wc_version="9.9.5")


@pytest.fixture(autouse=True)
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  events: list[Any] = []

  async def emit(event: Any, *, session: AsyncSession | None = None) -> None:
    events.append(event)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


@pytest.fixture(autouse=True)
def probe(monkeypatch: pytest.MonkeyPatch) -> Probe:
  recorder = Probe()
  monkeypatch.setattr(api_client, "test_connection_and_fetch_store_info", recorder)
  monkeypatch.setattr(settings, "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY", "test-key")
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP)
  enable(monkeypatch, "woocommerce")
  return recorder


async def handshake(session: AsyncSession, company: UUID, user_id: UUID, *, age: timedelta = timedelta(0), **columns: Any) -> tuple[UUID, str]:
  """A pending row and its state."""
  state = uuid4()
  values = {"status": "pending", "store_url": STORE, "oauth_state": state, "created_at": datetime.now(UTC) - age, **columns}
  return await insert(session, TABLE, company_id=company, user_id=user_id, **values), str(state)


def body(state: str, **overrides: Any) -> dict[str, Any]:
  return {"key_id": 1, "user_id": state, "consumer_key": "ck_new", "consumer_secret": "cs_new", "key_permissions": "read", **overrides}


def location(response: httpx.Response) -> str:
  assert response.status_code == 307
  return response.headers["location"]


async def assert_closed(session: AsyncSession, row_id: UUID, message: str) -> None:
  """Parked: the reason is stored, the state is consumed, and the keys and the store's settings are gone."""
  stored = await row(session, TABLE, row_id)
  assert (stored["status"], stored["error_message"], stored["oauth_state"]) == ("error", message, None)
  assert {column: stored[column] for column in STAGED} == dict.fromkeys(STAGED)


async def other_company(session: AsyncSession, user: User) -> UUID:
  return await insert_company(session, user.id, name="Annan AB")


class TestCallback:
  async def test_503_when_the_extension_is_disabled(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)
    response = await client.post(CALLBACK, json=body(str(uuid4())))
    assert (response.status_code, response.json()["code"]) == (503, "EXTENSION_DISABLED")

  async def test_503_when_the_encryption_key_is_missing(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, probe: Probe) -> None:
    monkeypatch.setattr(settings, "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY", "")
    response = await client.post(CALLBACK, json=body(str(uuid4())))
    assert (response.status_code, response.json()["code"], probe.calls) == (503, "NOT_CONFIGURED", [])

  async def test_400_for_a_body_that_is_not_json(self, client: httpx.AsyncClient) -> None:
    response = await client.post(CALLBACK, content="not json", headers={"Content-Type": "application/json"})
    assert (response.status_code, response.json()) == (400, {"error": "Invalid JSON body"})

  async def test_400_for_a_missing_or_non_uuid_state(self, client: httpx.AsyncClient) -> None:
    for sent in (body("not-a-uuid"), {"user_id": str(uuid4())}, ["x"]):
      response = await client.post(CALLBACK, json=sent)
      assert (response.status_code, response.json()) == (400, {"error": "Missing parameters"})

  async def test_404_for_an_unknown_or_consumed_state(self, app: FastAPI, session: AsyncSession, company: UUID, user: User, probe: Probe) -> None:
    # The store calls server to server: no session.
    _, active = await handshake(session, company, user.id, status="active", browser_confirmed_at=datetime.now(UTC), **STAGED)
    for state in (str(uuid4()), active):
      assert (await anonymous(app, "POST", CALLBACK, json=body(state))).status_code == 404
    assert probe.calls == []

  async def test_parks_the_row_and_answers_502_when_the_probe_fails(self, app: FastAPI, session: AsyncSession, company: UUID, user: User, probe: Probe) -> None:
    row_id, state = await handshake(session, company, user.id)
    probe.error = RuntimeError("403")
    response = await anonymous(app, "POST", CALLBACK, json=body(state, store_url="https://evil.example"))
    assert response.status_code == 502
    await assert_closed(session, row_id, "Nycklarna kunde inte verifieras mot butiken.")
    # The probe ran against the STORED store_url, not anything the caller sent.
    assert probe.calls == [WooCredentials(store_url=STORE, consumer_key="ck_new", consumer_secret="cs_new")]

  async def test_stores_a_firewall_refusal_as_the_reason_the_merchant_can_act_on(
    self, app: FastAPI, session: AsyncSession, company: UUID, user: User, probe: Probe
  ) -> None:
    row_id, state = await handshake(session, company, user.id)
    probe.error = WooCommerceApiError("WooCommerce API 403", 403, STORE_FIREWALL_CODE, {"bodyKind": "html"})
    assert (await anonymous(app, "POST", CALLBACK, json=body(state))).status_code == 502
    stored = await row(session, TABLE, row_id)
    assert stored["status"] == "error"
    assert "brandvägg" in stored["error_message"]
    assert stored["consumer_key_encrypted"] is None

  async def test_stages_the_verified_keys_and_leaves_the_row_pending(
    self, app: FastAPI, session: AsyncSession, company: UUID, user: User, emitted: list[Any]
  ) -> None:
    row_id, state = await handshake(session, company, user.id)
    response = await anonymous(app, "POST", CALLBACK, json=body(state))
    assert (response.status_code, response.json()) == (200, {"success": True, "activated": False})
    stored = await row(session, TABLE, row_id)
    # Nothing here activates, confirms or turns the feed on, and the state stays so the return leg can find the row.
    assert (stored["status"], stored["browser_confirmed_at"], stored["transaction_sync_enabled"], str(stored["oauth_state"])) == (
      "pending",
      None,
      False,
      state,
    )
    assert (stored["store_name"], stored["currency"], stored["prices_include_tax"], stored["wc_version"], stored["key_permissions"]) == (
      "Testbutiken",
      "SEK",
      True,
      "9.9.5",
      "read",
    )
    assert "ck_new" not in stored["consumer_key_encrypted"]
    assert decrypt_credential(stored["consumer_key_encrypted"]) == "ck_new"
    assert decrypt_credential(stored["consumer_secret_encrypted"]) == "cs_new"
    assert emitted == []

  async def test_a_duplicate_post_answers_200_and_never_probes_or_writes(
    self, app: FastAPI, session: AsyncSession, company: UUID, user: User, probe: Probe
  ) -> None:
    row_id, state = await handshake(session, company, user.id, **STAGED)
    before = await row(session, TABLE, row_id)
    response = await anonymous(app, "POST", CALLBACK, json=body(state, consumer_key="ck_forged"))
    assert (response.status_code, response.json()) == (200, {"success": True, "activated": False})
    assert probe.calls == []
    assert await row(session, TABLE, row_id) == before

  async def test_stages_a_slow_approval_past_the_handshake_ttl(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    row_id, state = await handshake(session, company, user.id, age=timedelta(minutes=45))
    assert (await anonymous(app, "POST", CALLBACK, json=body(state))).status_code == 200
    stored = await row(session, TABLE, row_id)
    assert stored["status"] == "pending"
    assert stored["consumer_key_encrypted"] is not None

  async def test_404_when_the_row_moved_on_or_was_staged_between_lookup_and_staging(
    self, app: FastAPI, session: AsyncSession, company: UUID, user: User, probe: Probe
  ) -> None:
    for change in ("status = 'error', oauth_state = NULL", "consumer_key_encrypted = 'first', consumer_secret_encrypted = 'first'"):
      row_id, state = await handshake(session, company, user.id)

      async def meanwhile(row_id: UUID = row_id, change: str = change) -> None:
        await session.execute(text(f"UPDATE {TABLE} SET {change} WHERE id = :id"), {"id": row_id})

      probe.meanwhile = meanwhile
      response = await anonymous(app, "POST", CALLBACK, json=body(state))
      assert (response.status_code, response.json()) == (404, {"error": "Unknown or expired state"})
      assert (await row(session, TABLE, row_id))["store_name"] is None
      await session.execute(text(f"DELETE FROM {TABLE} WHERE id = :id"), {"id": row_id})


class TestReturn:
  async def test_503_when_the_extension_is_disabled(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)
    assert (await client.get(RETURN, params={"success": "1", "user_id": str(uuid4())})).status_code == 503

  async def test_returns_to_the_brand_host_the_browser_arrived_on(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_brand(session, user)
    _, state = await handshake(session, company, user.id)
    params = {"success": "1", "user_id": state}
    direct = await client.get(RETURN, params=params, headers={"host": BRAND_HOST})
    assert location(direct) == f"https://{BRAND_HOST}/import?mode=woocommerce"
    # The web app's page of the path calls with its own origin; the API's host never decides.
    headers = {"Accept": "application/json", "Origin": f"https://{BRAND_HOST}", "X-Forwarded-Host": "api.example"}
    hop = await client.get(RETURN, params=params, headers=headers)
    assert hop.json() == {"redirect": f"https://{BRAND_HOST}/import?mode=woocommerce"}
    unknown = await client.get(RETURN, params=params, headers={"host": "evil.example"})
    assert location(unknown) == HOME

  async def test_sends_a_denial_back_to_the_brand_host(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await insert_brand(session, user)
    response = await client.get(RETURN, params={"success": "0", "user_id": str(uuid4())}, headers={"host": BRAND_HOST})
    assert location(response) == f"https://{BRAND_HOST}/import?mode=woocommerce&woocommerce_error=denied"

  async def test_a_denial_closes_the_pending_row_and_takes_back_what_was_staged(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    row_id, state = await handshake(session, company, user.id, **STAGED)
    assert location(await anonymous(app, "GET", RETURN, params={"success": "0", "user_id": state})) == f"{HOME}&woocommerce_error=denied"
    await assert_closed(session, row_id, "Anslutningen nekades i butiken.")
    assert location(await anonymous(app, "GET", RETURN, params={"user_id": "not-a-uuid"})) == f"{HOME}&woocommerce_error=denied"

  async def test_a_row_already_active_is_handed_over_and_its_state_consumed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    row_id, state = await handshake(session, company, user.id, status="active", browser_confirmed_at=datetime.now(UTC), **STAGED)
    assert location(await client.get(RETURN, params={"success": "1", "user_id": state})) == CONNECTED
    stored = await row(session, TABLE, row_id)
    assert (stored["status"], stored["oauth_state"], stored["consumer_key_encrypted"]) == ("active", None, "enc:key")

  async def test_sends_the_initiator_to_the_panel_and_neither_confirms_nor_activates(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, emitted: list[Any]
  ) -> None:
    row_id, state = await handshake(session, company, user.id, **STAGED)
    before = await row(session, TABLE, row_id)
    assert location(await client.get(RETURN, params={"success": "1", "user_id": state})) == HOME
    assert await row(session, TABLE, row_id) == before
    assert emitted == []

  async def test_parks_an_expired_pending_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    row_id, state = await handshake(session, company, user.id, age=timedelta(minutes=16), **STAGED)
    assert location(await client.get(RETURN, params={"success": "1", "user_id": state})) == f"{HOME}&woocommerce_error=expired"
    await assert_closed(session, row_id, connect.HANDSHAKE_EXPIRED_MESSAGE)

  @pytest.mark.parametrize("status", ["active", "pending"])
  async def test_takes_everything_back_when_a_different_user_completes_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User, status: str
  ) -> None:
    confirmed = {"browser_confirmed_at": datetime.now(UTC)} if status == "active" else {}
    row_id, state = await handshake(session, company, other_user.id, status=status, **confirmed, **STAGED)
    # Scoped to this row, never a blanket update.
    bystander, _ = await handshake(session, await other_company(session, user), user.id, store_url="https://annan.example.se", **STAGED)
    assert location(await client.get(RETURN, params={"success": "1", "user_id": state})) == f"{HOME}&woocommerce_error=wrong_user"
    await assert_closed(session, row_id, FLOW_INITIATOR_MISMATCH_MESSAGE)
    assert "annat användarkonto" in FLOW_INITIATOR_MISMATCH_MESSAGE
    assert (await row(session, TABLE, bystander))["status"] == "pending"

  async def test_an_anonymous_browser_goes_to_login_and_touches_nothing(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    row_id, state = await handshake(session, company, user.id, **STAGED)
    before = await row(session, TABLE, row_id)
    url = urlsplit(location(await anonymous(app, "GET", RETURN, params={"success": "1", "user_id": state}, headers={"host": "localhost:3000"})))
    assert (f"{url.scheme}://{url.netloc}", url.path) == (APP, "/login")
    assert parse_qs(url.query)["next"] == [f"{RETURN}?success=1&user_id={state}"]
    assert await row(session, TABLE, row_id) == before

  async def test_an_unknown_state_has_no_session_to_consult(self, app: FastAPI) -> None:
    assert location(await anonymous(app, "GET", RETURN, params={"success": "1", "user_id": str(uuid4())})) == CONNECTED

  async def test_a_missing_or_non_uuid_state_touches_no_row(self, app: FastAPI, session: AsyncSession) -> None:
    await session.execute(text(f"ALTER TABLE {TABLE} RENAME TO {TABLE}_gone"))
    for params in ({"success": "1"}, {"success": "1", "user_id": "not-a-uuid"}):
      assert location(await anonymous(app, "GET", RETURN, params=params)) == CONNECTED


class TestApproverBinding:
  async def test_the_initiators_browser_alone_never_activates_a_store(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Everything the return leg needs is in the authorize URL the initiator receives: the return URL and the state.
    row_id, state = await handshake(session, company, user.id, store_url="https://store.example")
    authorize = urlsplit(connect.build_authorize_url("https://store.example", state, APP))
    sent = parse_qs(authorize.query)
    assert (authorize.netloc, authorize.path, sent["scope"], sent["app_name"]) == ("store.example", "/wc-auth/v1/authorize", ["read"], ["Fortknox"])
    assert sent["callback_url"] == [f"{settings.API_BASE_URL}{CALLBACK}"]
    [return_url] = sent["return_url"]
    assert return_url == f"{APP}{RETURN}"

    # Someone else approved in wp-admin: the callback staged the store's keys on the initiator's pending row.
    assert (await client.post(CALLBACK, json=body(state))).status_code == 200
    response = await client.get(RETURN, params={"success": "1", "user_id": sent["user_id"][0]})
    assert "woocommerce_connected=true" not in location(response)
    assert (await row(session, TABLE, row_id))["status"] == "pending"


class TestConnectHelpers:
  async def test_the_typed_suffix_is_unmasked_and_compared_with_the_keys_end(self) -> None:
    assert connect.normalize_key_suffix(" ***ABC1234 ") == "abc1234"
    assert connect.normalize_key_suffix("\u2026abc1234") == "abc1234"
    assert connect.normalize_key_suffix("abc123") is None
    assert connect.key_suffix_matches("ck_0000abc1234", "abc1234")
    assert not connect.key_suffix_matches("ck_0000abc1234", "abc1235")

  async def test_activation_needs_the_keys_the_confirmation_and_the_ttl(self, session: AsyncSession, company: UUID, user: User) -> None:
    confirmed = {"browser_confirmed_at": datetime.now(UTC)}
    for age, columns in (
      (timedelta(0), STAGED),
      (timedelta(0), confirmed),
      (timedelta(minutes=16), {**STAGED, **confirmed}),
    ):
      row_id, _ = await handshake(session, company, user.id, age=age, **columns)
      assert (await connect.activate_if_complete(session, row_id)).outcome == "incomplete"
      await session.execute(text(f"DELETE FROM {TABLE} WHERE id = :id"), {"id": row_id})

    row_id, _ = await handshake(session, company, user.id, **STAGED, **confirmed)
    result = await connect.activate_if_complete(session, row_id)
    assert (result.outcome, result.connection) == (
      "activated",
      {"id": str(row_id), "company_id": str(company), "user_id": str(user.id), "store_url": STORE},
    )
    stored = await row(session, TABLE, row_id)
    assert (stored["transaction_sync_enabled"], stored["oauth_state"]) == (True, None)
    assert stored["last_order_synced_at"] == stored["connected_at"]
    # Replayed: an active row is never activated again.
    assert (await connect.activate_if_complete(session, row_id)).outcome == "incomplete"
    # The same store at another company: 23505.
    second, _ = await handshake(session, await other_company(session, user), user.id, **STAGED, **confirmed)
    assert (await connect.activate_if_complete(session, second)).outcome == "conflict"

  async def test_probe_failures_are_told_apart(self) -> None:
    def kind(status: int, code: str | None = None, **diagnostics: Any) -> str:
      return classify_probe_failure(WooCommerceApiError("x", status, code, diagnostics))

    assert kind(403) == kind(401) == "credentials"
    assert kind(403, STORE_FIREWALL_CODE) == "firewall"
    assert kind(404) == "not_found"
    assert kind(0) == kind(503) == "unreachable"
    assert kind(0, UNSAFE_STORE_URL_CODE, guardReason="redirect_blocked") == "redirect"
    assert kind(0, UNSAFE_STORE_URL_CODE, guardReason="private_address") == "store_url"
    assert kind(0, api_client.INVALID_STORE_URL_CODE) == "store_url"
    assert kind(418) == classify_probe_failure(RuntimeError("x")) == "unknown"
