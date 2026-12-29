"""Ports of src/extensions/general/shopify/__tests__/api-routes.test.ts (19), order-contact-route.test.ts (12) and
credentials.test.ts (5).

The TS queued Supabase answers; here the connections and orders are real rows, read back after the call. The store probe, the
sync, the capability check and the rate limiter are the doubles."""

import base64
import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth.rate_limit_http import RateLimitResult
from api.common.route_context import request_user
from api.integrations.registry import extension_registry
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.settings import settings
from api.shopify import api_client, credentials, extension, order_contact_route, order_sync
from api.shopify.api_client import ShopifyApiError, ShopifyConnectError, ShopifyOrderContact, ShopifySession
from api.shopify.credentials import ShopifyCredentials, decrypt_credential, encrypt_credential
from api.shopify.order_sync import ShopifySyncSummary
from api.shopify.types import ShopifyShopInfo
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.enable_banking_harness import RecordingEmit, RecordingLog, body_of, make_ctx, make_request
from api.tests.ledger.owner_fakes import fake_if_stubbed, guard_sandbox
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.conftest import insert, row
from api.tests.webshops.order_rows import insert_order
from api.transactions import feed_connector_routes
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

SHOP = "minbutik.myshopify.com"
CURSOR = datetime(2026, 9, 14, tzinfo=UTC)
CONNECT_BODY = {"shop_domain": SHOP, "client_id": "client-id", "client_secret": "client-secret"}


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY", "test-key")


class TestCredentials:
  def test_round_trips_a_credential(self) -> None:
    ciphertext = encrypt_credential("shpca_client_secret_123")
    assert "shpca" not in ciphertext
    assert decrypt_credential(ciphertext) == "shpca_client_secret_123"

  def test_uses_a_fresh_iv_per_encryption(self) -> None:
    a, b = encrypt_credential("same-input"), encrypt_credential("same-input")
    assert a != b
    assert decrypt_credential(a) == decrypt_credential(b) == "same-input"

  def test_rejects_tampered_ciphertext(self) -> None:
    ciphertext = encrypt_credential("secret")
    raw = bytearray(base64.urlsafe_b64decode(ciphertext + "=" * (-len(ciphertext) % 4)))
    raw[-1] ^= 0xFF
    with pytest.raises(Exception):  # noqa: B017 - as the TS: any failure
      decrypt_credential(base64.urlsafe_b64encode(raw).rstrip(b"=").decode())

  def test_raises_without_the_env_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY", "")
    assert credentials.is_shopify_configured() is False
    with pytest.raises(RuntimeError, match="SHOPIFY_CREDENTIALS_ENCRYPTION_KEY"):
      encrypt_credential("x")

  def test_credentials_of_decrypts_a_connection_and_refuses_missing_credentials(self) -> None:
    connection = {
      "shop_domain": SHOP,
      "client_id_encrypted": encrypt_credential("client-id"),
      "client_secret_encrypted": encrypt_credential("client-secret"),
    }
    assert credentials.credentials_of(connection) == ShopifyCredentials(SHOP, "client-id", "client-secret")
    with pytest.raises(ValueError, match="no stored credentials"):
      credentials.credentials_of({"shop_domain": SHOP, "client_id_encrypted": None, "client_secret_encrypted": None})


class World:
  """The company, its connections, and one call of a registered Shopify route."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.log: RecordingLog
    self.emit: RecordingEmit
    ctx, self.log, self.emit = make_ctx(session, company, user.id)
    self.ctx = dataclasses.replace(ctx, extension_id="shopify")
    self.capability = AsyncSpy(None)
    self.probe = AsyncSpy(ShopifyShopInfo(name="Testbutiken", currency="SEK"))
    self.sync = AsyncSpy(ShopifySyncSummary())
    self.store_session = AsyncSpy(ShopifySession(SHOP, "token-1"))
    self.contact = AsyncSpy(None)
    for module in (extension, order_contact_route, feed_connector_routes):
      monkeypatch.setattr(module, "require_capability", self.capability)
      monkeypatch.setattr(module, "check_rate_limit", AsyncSpy(RateLimitResult(ok=True)))
    monkeypatch.setattr(api_client, "test_connection_and_fetch_shop_info", self.probe)
    monkeypatch.setattr(api_client, "create_shopify_session", self.store_session)
    monkeypatch.setattr(api_client, "fetch_order_contact", self.contact)
    monkeypatch.setattr(order_sync, "sync_shopify_orders", self.sync)
    fake_if_stubbed(monkeypatch, onboarding_service, "guard_sandbox", guard_sandbox)
    fake_if_stubbed(monkeypatch, onboarding_service, "sandbox_blocked_response", lambda: JSONResponse({"error": "sandlåda", "sandbox_blocked": True}, 403))

  async def connect(self, **columns: Any) -> UUID:
    values = {
      "company_id": self.company,
      "user_id": self.user.id,
      "shop_domain": SHOP,
      "status": "active",
      "client_id_encrypted": encrypt_credential("client-id"),
      "client_secret_encrypted": encrypt_credential("client-secret"),
      "last_order_synced_at": CURSOR,
      "connected_at": CURSOR,
      **columns,
    }
    return await insert(self.session, "shopify_connections", **values)

  async def connections(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM shopify_connections WHERE company_id = :c"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]

  async def call(self, method: str, path: str, body: Any = None, *, request: Request | None = None) -> Response:
    route = next((r for r in extension.shopify_extension.api_routes or [] if (r.method, r.path) == (method, path)), None)
    assert route is not None, f"{method} {path} must be registered"
    return await route.handler(request or make_request(method, path, body, raw=b"" if body is None else None), self.ctx)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, company, user, monkeypatch)


async def make_sandbox(world: World) -> None:
  await world.session.execute(
    text("INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)"), {"u": world.user.id, "c": world.company}
  )


@pytest.mark.asyncio
class TestStatus:
  async def test_prefers_the_active_connection_and_reports_configured(self, world: World) -> None:
    active = await world.connect(created_at=datetime(2026, 9, 1, tzinfo=UTC))
    await world.connect(status="revoked", created_at=datetime(2026, 9, 2, tzinfo=UTC))
    response = await world.call("GET", "/status")
    assert response.status_code == 200
    body = body_of(response)
    assert body["configured"] is True
    assert body["connection"]["id"] == str(active)
    # Never the encrypted credentials.
    assert list(body["connection"]) == [
      "id",
      "status",
      "shop_domain",
      "shop_name",
      "currency",
      "error_message",
      "connected_at",
      "transaction_sync_enabled",
      "last_order_synced_at",
    ]


@pytest.mark.asyncio
class TestConnect:
  async def test_blocks_anonymous_sandbox_users_before_any_external_call(self, world: World) -> None:
    world.ctx = dataclasses.replace(world.ctx, is_anonymous=True)
    response = await world.call("POST", "/connect", {})
    assert response.status_code == 403
    assert body_of(response)["sandbox_blocked"] is True
    assert world.probe.calls == []

  async def test_blocks_a_sandbox_company(self, world: World) -> None:
    await make_sandbox(world)
    response = await world.call("POST", "/connect", CONNECT_BODY)
    assert response.status_code == 403
    assert body_of(response)["sandbox_blocked"] is True
    assert world.probe.calls == []

  async def test_returns_403_when_not_entitled(self, world: World) -> None:
    world.capability.answer = JSONResponse({"capability_blocked": True}, 403)
    assert (await world.call("POST", "/connect", CONNECT_BODY)).status_code == 403
    assert world.capability.last[2] == "shopify_sync"

  async def test_answers_503_without_the_encryption_key(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SHOPIFY_CREDENTIALS_ENCRYPTION_KEY", "")
    assert (await world.call("POST", "/connect", CONNECT_BODY)).status_code == 503

  @pytest.mark.parametrize("raw", [b"", b"not json", b"[]"])
  async def test_reads_an_unreadable_body_as_empty(self, world: World, raw: bytes) -> None:
    response = await world.call("POST", "/connect", request=make_request("POST", "/connect", raw=raw))
    assert response.status_code == 400

  async def test_rejects_a_non_myshopify_domain_with_400(self, world: World) -> None:
    response = await world.call("POST", "/connect", {**CONNECT_BODY, "shop_domain": "https://minbutik.se"})
    assert response.status_code == 400
    assert body_of(response)["error"] == "Ange butikens myshopify.com-adress, t.ex. minbutik.myshopify.com."

  async def test_rejects_missing_client_credentials_with_400(self, world: World) -> None:
    response = await world.call("POST", "/connect", {"shop_domain": SHOP, "client_id": "x"})
    assert response.status_code == 400
    assert body_of(response)["error"] == "Ange både appens klient-ID och klienthemlighet."

  async def test_returns_409_when_an_active_connection_already_exists(self, world: World) -> None:
    await world.connect(shop_domain="annan.myshopify.com")
    assert (await world.call("POST", "/connect", CONNECT_BODY)).status_code == 409
    assert world.probe.calls == []

  async def test_returns_409_when_the_store_is_connected_to_another_company(self, world: World) -> None:
    await world.connect(company_id=await make_company(world.session, world.user, name="Annan AB"))
    response = await world.call("POST", "/connect", CONNECT_BODY)
    assert response.status_code == 409
    assert body_of(response)["error"] == "Butiken är redan ansluten till ett företag."
    assert await world.connections() == []

  async def test_rejects_with_400_when_the_credential_probe_fails(self, world: World) -> None:
    world.probe.answer = Exception("401")
    assert (await world.call("POST", "/connect", CONNECT_BODY)).status_code == 400

  async def test_names_the_permission_the_store_has_not_approved(self, world: World) -> None:
    refused = ShopifyApiError("Shopify GraphQL error: Access denied for orders field.", 403, "ACCESS_DENIED")
    world.probe.answer = ShopifyConnectError("orders_scope_not_granted", refused, ["read_products"])
    response = await world.call("POST", "/connect", CONNECT_BODY)
    assert response.status_code == 400
    error = body_of(response)["error"]
    assert "har inte godkänt behörigheten read_orders" in error
    assert SHOP in error
    assert "read_products" in error
    # The cause and the granted scopes reach the log, so the next ticket is answered from the log line alone.
    message, fields = world.log.calls["warn"][0]
    assert message == "[shopify] Credential probe failed"
    assert (fields["kind"], fields["grantedScopes"]) == ("orders_scope_not_granted", ["read_products"])
    # Nothing is stored for a store that cannot be read.
    assert await world.connections() == []

  async def test_answers_502_when_shopify_could_not_be_reached(self, world: World) -> None:
    world.probe.answer = ShopifyConnectError("unreachable", ShopifyApiError("Shopify API 500", 500))
    assert (await world.call("POST", "/connect", CONNECT_BODY)).status_code == 502

  async def test_verifies_encrypts_and_activates_on_the_happy_path(self, world: World) -> None:
    response = await world.call("POST", "/connect", {**CONNECT_BODY, "shop_domain": "MinButik"})
    assert response.status_code == 200
    [stored] = await world.connections()
    assert body_of(response) == {"success": True, "connection_id": str(stored["id"])}
    assert stored["status"] == "active"
    # The order cursor starts at the connection moment: without this the first sync would backfill history the merchant
    # already booked from the bank side (#2631).
    assert stored["connected_at"] is not None
    assert stored["last_order_synced_at"] == stored["connected_at"]
    assert (stored["shop_name"], stored["currency"], stored["transaction_sync_enabled"]) == ("Testbutiken", "SEK", True)
    # The bare handle was normalized before probing and storing.
    assert stored["shop_domain"] == SHOP
    assert world.probe.last[0] == ShopifyCredentials(SHOP, "client-id", "client-secret")
    # Secrets never stored in plaintext, and they decrypt back.
    assert "client-id" not in stored["client_id_encrypted"]
    assert decrypt_credential(stored["client_id_encrypted"]) == "client-id"
    assert decrypt_credential(stored["client_secret_encrypted"]) == "client-secret"
    assert world.emit.wire() == [
      {
        "type": "shopify.connected",
        "payload": {"connectionId": str(stored["id"]), "shopDomain": SHOP, "userId": str(world.user.id), "companyId": str(world.company)},
      }
    ]

  async def test_a_failed_event_does_not_block_the_connect(self, world: World) -> None:
    world.emit.error = Exception("bus down")
    assert (await world.call("POST", "/connect", CONNECT_BODY)).status_code == 200
    assert len(await world.connections()) == 1


@pytest.mark.asyncio
class TestSync:
  async def test_returns_404_without_an_active_connection(self, world: World) -> None:
    await world.connect(company_id=await make_company(world.session, world.user, name="Annan AB"))
    assert (await world.call("POST", "/sync")).status_code == 404
    assert world.sync.calls == []

  async def test_runs_the_sync_and_returns_the_summary(self, world: World) -> None:
    connection = await world.connect()
    world.sync.answer = ShopifySyncSummary(fetched=3, refunds_fetched=1, inserted=4, deadline_reached=True)
    response = await world.call("POST", "/sync")
    assert response.status_code == 200
    assert body_of(response)["transactions"] == {
      "fetched": 3,
      "refundsFetched": 1,
      "inserted": 4,
      "updated": 0,
      "unchanged": 0,
      "frozenFlagged": 0,
      "crossMarked": 0,
      "errors": 0,
      "deadlineReached": True,
    }
    session, synced = world.sync.last
    assert session is world.session
    # The sync reads the credentials off the row.
    assert synced["id"] == str(connection)
    assert credentials.credentials_of(synced).client_secret == "client-secret"


@pytest.mark.asyncio
class TestBackfill:
  @pytest.mark.parametrize("start", [None, "igar", "2026-02-31", "3000-01-01", "1990-01-01"])
  async def test_rejects_a_date_it_cannot_honour_with_400(self, world: World, start: str | None) -> None:
    await world.connect()
    response = await world.call("POST", "/backfill", {} if start is None else {"from": start})
    assert response.status_code == 400
    assert world.sync.calls == []

  async def test_returns_404_without_an_active_connection(self, world: World) -> None:
    assert (await world.call("POST", "/backfill", {"from": "2026-01-01"})).status_code == 404
    assert world.sync.calls == []

  async def test_moves_the_cursor_to_the_chosen_date_and_syncs_from_there(self, world: World) -> None:
    connection = await world.connect()
    world.sync.answer = ShopifySyncSummary(fetched=4, inserted=4)
    response = await world.call("POST", "/backfill", {"from": "2026-01-01"})
    assert response.status_code == 200
    body = body_of(response)
    assert body["from"] == "2026-01-01T00:00:00.000Z"
    assert body["transactions"]["inserted"] == 4
    assert (await row(world.session, "shopify_connections", connection))["last_order_synced_at"] == datetime(2026, 1, 1, tzinfo=UTC)
    # The sync must see the moved cursor, not the stored one.
    assert world.sync.last[1]["last_order_synced_at"] == "2026-01-01T00:00:00.000Z"


@pytest.mark.asyncio
class TestTransactionSyncToggle:
  async def test_rejects_a_non_boolean_enabled_with_400(self, world: World) -> None:
    assert (await world.call("POST", "/transaction-sync", {"enabled": "yes"})).status_code == 400

  async def test_persists_the_toggle_for_the_active_connection(self, world: World) -> None:
    connection = await world.connect(transaction_sync_enabled=True)
    assert (await world.call("POST", "/transaction-sync", {"enabled": False})).status_code == 200
    assert (await row(world.session, "shopify_connections", connection))["transaction_sync_enabled"] is False


@pytest.mark.asyncio
class TestDisconnect:
  async def test_returns_404_when_no_connection_exists(self, world: World) -> None:
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 404

  async def test_revokes_never_deletes_drops_credentials_and_emits_the_audit_event(self, world: World) -> None:
    connection = await world.connect()
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 200
    stored = await row(world.session, "shopify_connections", connection)
    assert (stored["status"], stored["client_id_encrypted"], stored["client_secret_encrypted"]) == ("revoked", None, None)
    [emitted] = world.emit.wire()
    assert emitted["type"] == "shopify.disconnected"
    assert (emitted["payload"]["shopDomain"], emitted["payload"]["reason"]) == (SHOP, "user")


CONTACT_PATH = "/orders/:id/customer"


@pytest.fixture
def shopify_registered() -> Iterator[None]:
  """shopify in the extension registry for the case that goes through the /extensions/ext dispatcher: the core-only run
  (FORTKNOX_INTEGRATIONS_ENABLED empty) does not load it."""
  if extension_registry.get(extension.shopify_extension.id) is not None:
    yield
    return
  extension_registry.register(extension.shopify_extension)
  try:
    yield
  finally:
    extension_registry.unregister(extension.shopify_extension.id)


def contact_request(order_id: object) -> Request:
  """What the dispatcher hands the handler: the path param as `_id`."""
  request = make_request("GET", f"/orders/{order_id}/customer", raw=b"")
  return Request({**request.scope, "query_string": f"_id={order_id}".encode()}, request.receive)


async def shopify_order(world: World, **overrides: Any) -> UUID:
  return await insert_order(world.session, world.company, world.user, **{"platform": "shopify", "store_scope": SHOP, **overrides})


@pytest.mark.asyncio
class TestOrderContactRoute:
  async def call(self, world: World, order_id: object) -> Response:
    return await world.call("GET", CONTACT_PATH, request=contact_request(order_id))

  async def test_is_registered_on_the_extension_write_gated_at_the_path_the_dialog_calls(self) -> None:
    routes = [r for r in extension.shopify_extension.api_routes or [] if (r.method, r.path) == ("GET", CONTACT_PATH)]
    assert routes == [order_contact_route.shopify_order_contact_route]
    assert routes[0].require_write is True

  @pytest.mark.usefixtures("shopify_registered")
  async def test_returns_401_through_the_dispatcher_when_not_authenticated(self, world: World, app: FastAPI) -> None:
    order_id = await shopify_order(world)
    override = app.dependency_overrides.pop(request_user)
    try:
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
        response = await anonymous.get(f"/extensions/ext/shopify/orders/{order_id}/customer")
    finally:
      app.dependency_overrides[request_user] = override
    assert response.status_code == 401
    assert world.contact.calls == []

  async def test_blocks_a_sandbox_session_before_any_external_call(self, world: World) -> None:
    world.ctx = dataclasses.replace(world.ctx, is_anonymous=True)
    response = await self.call(world, await shopify_order(world))
    assert response.status_code == 403
    assert body_of(response)["sandbox_blocked"] is True
    assert world.contact.calls == []

  async def test_returns_the_capability_block_when_the_company_lacks_the_feed(self, world: World) -> None:
    world.capability.answer = JSONResponse({"error": "blocked", "capability_blocked": True}, 403)
    assert (await self.call(world, await shopify_order(world))).status_code == 403
    assert world.contact.calls == []

  async def test_returns_400_for_an_id_that_is_not_a_uuid(self, world: World) -> None:
    assert (await self.call(world, "1001")).status_code == 400

  async def test_returns_404_when_the_order_is_not_one_of_the_companys_shopify_orders(self, world: World) -> None:
    await world.connect()
    assert (await self.call(world, uuid4())).status_code == 404
    # Scoped to the active company, never by id alone.
    other = await make_company(world.session, world.user, name="Annan AB")
    foreign = await insert_order(world.session, other, world.user, platform="shopify", store_scope=SHOP)
    response = await self.call(world, foreign)
    assert response.status_code == 404
    assert body_of(response)["error"] == "Ordern hittades inte."
    assert world.contact.calls == []

  @pytest.mark.parametrize("overrides", [{"platform": "woocommerce"}, {"row_type": "refund"}], ids=["a WooCommerce order", "a refund row"])
  async def test_returns_404_for_another_kind_of_row(self, world: World, overrides: dict[str, Any]) -> None:
    await world.connect()
    response = await self.call(world, await shopify_order(world, **overrides))
    assert response.status_code == 404
    assert body_of(response)["error"] == "Ordern hittades inte."
    assert world.contact.calls == []

  async def test_returns_404_when_the_orders_store_is_no_longer_connected(self, world: World) -> None:
    await world.connect(status="revoked")
    await world.connect(shop_domain="annan.myshopify.com")
    response = await self.call(world, await shopify_order(world))
    assert response.status_code == 404
    assert body_of(response)["error"] == "Ingen ansluten Shopify-butik."
    assert world.contact.calls == []

  async def test_answers_with_the_billing_contact_and_writes_nothing(self, world: World) -> None:
    connection = await world.connect()
    order_id = await shopify_order(world)
    before = await row(world.session, "webshop_orders", order_id), await row(world.session, "shopify_connections", connection)
    world.contact.answer = ShopifyOrderContact(name="Anna Andersson", company="Kund AB", email="kund@example.se", withheld=[])
    response = await self.call(world, order_id)
    assert response.status_code == 200
    assert body_of(response) == {"name": "Anna Andersson", "company": "Kund AB", "email": "kund@example.se", "withheld": []}
    # The order's own Shopify id, against the order's own store.
    assert world.contact.last[1] == "1001"
    assert world.store_session.last[0] == ShopifyCredentials(SHOP, "client-id", "client-secret")
    # Read-only: the order row keeps carrying no names (crm#1032).
    assert before == (await row(world.session, "webshop_orders", order_id), await row(world.session, "shopify_connections", connection))

  async def test_passes_withheld_fields_through_as_nulls_the_dialog_can_explain(self, world: World) -> None:
    await world.connect()
    world.contact.answer = ShopifyOrderContact(name=None, company=None, email=None, withheld=["name", "company", "email"])
    response = await self.call(world, await shopify_order(world))
    assert response.status_code == 200
    assert body_of(response) == {"name": None, "company": None, "email": None, "withheld": ["name", "company", "email"]}

  async def test_returns_404_when_the_store_no_longer_has_the_order(self, world: World) -> None:
    await world.connect()
    response = await self.call(world, await shopify_order(world))
    assert response.status_code == 404
    assert body_of(response)["error"] == "Ordern finns inte längre i Shopify."

  async def test_returns_502_when_shopify_fails_without_touching_the_connection(self, world: World) -> None:
    connection = await world.connect()
    before = await row(world.session, "shopify_connections", connection)
    world.contact.answer = ShopifyApiError("Shopify API 503", 503)
    assert (await self.call(world, await shopify_order(world))).status_code == 502
    assert await row(world.session, "shopify_connections", connection) == before
