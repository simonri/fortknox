"""Port of src/extensions/general/woocommerce/__tests__/api-routes.test.ts (25). The TS queued Supabase answers; here the
connections are real rows, read back after the call."""

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.rate_limit_http import RateLimitResult
from api.companies.branding import clear_brand_cache
from api.models.user import User
from api.settings import settings
from api.tests.banking.enable_banking_harness import body_of, make_request
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.conftest import APP, BRAND_HOST, insert, insert_brand
from api.tests.webshops.woocommerce_world import STORE, World
from api.woocommerce import extension
from api.woocommerce.api_client import STORE_FIREWALL_CODE, WooCommerceApiError, WooCredentials
from api.woocommerce.credentials import decrypt_credential
from api.woocommerce.order_sync import WooCommerceSyncSummary
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse

pytestmark = pytest.mark.asyncio

MANUAL = {"store_url": STORE, "consumer_key": " ck_x ", "consumer_secret": "cs_y"}


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  signed_in = World(session, company, user, monkeypatch)
  await signed_in.sign_in()
  return signed_in


def at(minute: int) -> datetime:
  return datetime(2026, 9, 1, 12, minute, tzinfo=UTC)


class TestStatus:
  async def test_prefers_the_active_connection_and_reports_configured(self, world: World) -> None:
    active = await world.connect(created_at=at(1))
    await world.attempt("revoked", created_at=at(2))
    response = await world.call("GET", "/status")
    assert response.status_code == 200
    body = body_of(response)
    assert body["configured"] is True
    assert body["connection"] == body["connections"][0]
    # Never the encrypted credentials, and no skipped-orders key while there are none.
    assert body["connection"] == {
      "id": str(active),
      "status": "active",
      "store_url": STORE,
      "store_name": None,
      "currency": None,
      "error_message": None,
      "connected_at": "2026-09-14T00:00:00+00:00",
      "transaction_sync_enabled": False,
      "last_order_synced_at": "2026-09-14T00:00:00+00:00",
    }

  async def test_lists_a_failed_attempt_on_another_store_not_the_ones_before_a_store_connected(self, world: World) -> None:
    for minute in range(5):
      await world.attempt("error", created_at=at(minute))
    other = await world.attempt("error", store_url="https://www.shop.example.se", created_at=at(5))
    for minute in range(6, 14):
      await world.attempt("error", created_at=at(minute))
    await world.attempt("revoked", created_at=at(14))
    live = await world.connect(created_at=at(15))
    body = body_of(await world.call("GET", "/status"))
    assert [c["id"] for c in body["connections"]] == [str(live), str(other)]
    assert body["connection"]["id"] == str(live)

  async def test_shows_the_newest_row_when_every_store_was_disconnected(self, world: World) -> None:
    await world.attempt("error", created_at=at(1))
    gone = await world.attempt("revoked", connected_at=at(1), created_at=at(2))
    body = body_of(await world.call("GET", "/status"))
    assert [c["id"] for c in body["connections"]] == [str(gone)]

  async def test_does_not_bring_back_a_failed_attempt_the_user_removed(self, world: World) -> None:
    await world.attempt("error", created_at=at(1))
    await world.attempt("revoked", created_at=at(2))
    body = body_of(await world.call("GET", "/status"))
    assert (body["connections"], body["connection"]) == ([], None)

  async def skip_orders(self, world: World, company: UUID, orders: list[Any]) -> None:
    await insert(
      world.session,
      "extension_data",
      company_id=company,
      user_id=world.user.id,
      extension_id="woocommerce",
      key="skipped_currency_orders:shop.example.se",
      value=json.dumps({"orders": orders}),
    )

  def order(self, order_id: int) -> dict[str, Any]:
    seen = "2026-09-01T00:00:00.000Z"
    return {
      "order_id": order_id,
      "order_number": str(order_id),
      "order_date": "2026-08-01",
      "currency": "&euro;",
      "first_seen_at": seen,
      "last_seen_at": seen,
    }

  async def test_attaches_the_durable_skipped_orders_list_to_its_store(self, world: World) -> None:
    await world.connect(created_at=at(2))
    await world.connect(store_url="https://b.example.se", created_at=at(1))
    await self.skip_orders(world, world.company, [self.order(n) for n in range(1, 61)] + [{"order_id": "7"}, None])
    [first, second] = body_of(await world.call("GET", "/status"))["connections"]
    # An exact count, the oldest fifty, and nothing malformed.
    assert first["skipped_currency_orders"] == {"count": 60, "orders": [self.order(n) for n in range(1, 51)]}
    assert "skipped_currency_orders" not in second

  async def test_reads_only_the_companys_own_skipped_orders(self, world: World) -> None:
    await world.connect()
    await self.skip_orders(world, await make_company(world.session, world.user, name="Annan AB"), [self.order(7)])
    assert "skipped_currency_orders" not in body_of(await world.call("GET", "/status"))["connection"]

  async def test_still_answers_when_the_skipped_orders_list_cannot_be_read(self, world: World) -> None:
    connection = await world.connect()
    await world.session.execute(text("ALTER TABLE extension_data RENAME TO extension_data_gone"))
    body = body_of(await world.call("GET", "/status"))
    assert body["connection"]["id"] == str(connection)
    assert "skipped_currency_orders" not in body["connection"]
    assert world.log.calls["warn"][0][0] == "[woocommerce] Could not read the skipped-orders list"


class TestConnect:
  async def test_blocks_anonymous_sandbox_users_before_anything_is_stored(self, world: World) -> None:
    world.ctx = dataclasses.replace(world.ctx, is_anonymous=True)
    response = await world.call("POST", "/connect", {"store_url": STORE})
    assert response.status_code == 403
    assert body_of(response)["sandbox_blocked"] is True
    assert await world.connections() == []

  async def test_blocks_a_sandbox_company(self, world: World) -> None:
    await world.make_sandbox()
    for path in ("/connect", "/manual-connect"):
      response = await world.call("POST", path, MANUAL)
      assert (response.status_code, body_of(response)["sandbox_blocked"]) == (403, True)
    assert (await world.connections(), world.probe.calls) == ([], [])

  async def test_returns_403_when_not_entitled(self, world: World) -> None:
    world.capability.answer = JSONResponse({"capability_blocked": True}, 403)
    assert (await world.call("POST", "/connect", {"store_url": STORE})).status_code == 403
    assert world.capability.last[2] == "woocommerce_sync"

  @pytest.mark.parametrize("path", ["/connect", "/manual-connect", "/verify-store"])
  async def test_answers_the_rate_limiters_refusal(self, world: World, path: str) -> None:
    world.rate_limit.answer = RateLimitResult(ok=False, response=JSONResponse({"error": "limit"}, 429))
    assert (await world.call("POST", path, MANUAL)).status_code == 429
    assert (await world.connections(), world.probe.calls) == ([], [])

  async def test_answers_503_without_the_encryption_key(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY", "")
    assert (await world.call("POST", "/connect", {"store_url": STORE})).status_code == 503

  @pytest.mark.parametrize("raw", [b"", b"not json", b"[]", b'{"store_url": 1}', b'{"store_url": "http://insecure.se"}'])
  async def test_rejects_an_invalid_or_http_store_url_with_400(self, world: World, raw: bytes) -> None:
    response = await world.call("POST", "/connect", request=make_request("POST", "/connect", raw=raw))
    assert (response.status_code, body_of(response)) == (400, {"error": "Ange butikens adress som en giltig https-URL."})

  async def test_stages_a_pending_row_and_returns_the_authorize_url(self, world: World) -> None:
    response = await world.call("POST", "/connect", {"store_url": "Shop.Example.se/"})
    assert response.status_code == 200
    [stored] = await world.connections()
    assert (stored["store_url"], stored["status"], stored["user_id"]) == (STORE, "pending", world.user.id)
    url = urlsplit(body_of(response)["url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{STORE}/wc-auth/v1/authorize"
    query = {key: value for key, [value] in parse_qs(url.query).items()}
    assert query["scope"] == "read"
    assert query["user_id"] == str(stored["oauth_state"])
    assert query["callback_url"] == f"{settings.API_BASE_URL.removesuffix('/')}/extensions/woocommerce/callback"
    assert query["return_url"] == f"{APP}/extensions/woocommerce/return"

  async def test_sends_the_browser_back_to_the_brand_host_while_the_callback_stays_canonical(self, world: World) -> None:
    await insert_brand(world.session, world.user)
    clear_brand_cache()
    request = make_request("POST", "/connect", {"store_url": STORE})
    headers = [(name, value) for name, value in request.scope["headers"] if name != b"host"]
    response = await world.call("POST", "/connect", request=Request({**request.scope, "headers": [*headers, (b"host", BRAND_HOST.encode())]}, request.receive))
    query = parse_qs(urlsplit(body_of(response)["url"]).query)
    assert query["return_url"] == [f"https://{BRAND_HOST}/extensions/woocommerce/return"]
    assert query["callback_url"] == [f"{settings.API_BASE_URL.removesuffix('/')}/extensions/woocommerce/callback"]


class TestExistingConnection:
  async def test_409_for_a_store_that_is_active_or_mid_handshake(self, world: World) -> None:
    await world.connect()
    response = await world.call("POST", "/connect", {"store_url": STORE})
    assert response.status_code == 409
    assert body_of(response)["error"] == "Butiken är redan ansluten. Koppla från den först om du vill ansluta om den."
    # Another store of the same company is untouched by that, and a double-click starts one handshake.
    assert (await world.call("POST", "/connect", {"store_url": "b.example.se"})).status_code == 200
    response = await world.call("POST", "/connect", {"store_url": "b.example.se"})
    assert (response.status_code, body_of(response)["error"]) == (409, "En anslutning pågår redan. Vänta och försök igen.")

  async def test_a_stale_attempt_is_superseded_with_its_state_and_keys_wiped(self, world: World) -> None:
    old = await world.staged(created_at=datetime.now(UTC) - timedelta(minutes=5), currency="SEK", key_permissions="read")
    elsewhere = await world.staged(store_url="https://b.example.se", created_at=datetime.now(UTC) - timedelta(minutes=5))
    assert (await world.call("POST", "/connect", {"store_url": STORE})).status_code == 200
    stored = await world.stored(old)
    assert (stored["status"], stored["error_message"]) == ("error", "Superseded by new connection attempt")
    wiped = ("oauth_state", "consumer_key_encrypted", "consumer_secret_encrypted", "currency", "key_permissions")
    assert [stored[column] for column in wiped] == [None] * 5
    assert (await world.stored(elsewhere))["status"] == "pending"


class TestManualConnect:
  async def test_rejects_missing_keys_with_400(self, world: World) -> None:
    response = await world.call("POST", "/manual-connect", {"store_url": STORE, "consumer_key": "ck_x"})
    assert (response.status_code, body_of(response)) == (400, {"error": "Ange både konsumentnyckel och konsumenthemlighet."})
    assert world.probe.calls == []

  async def test_rejects_with_400_when_the_credential_probe_fails(self, world: World) -> None:
    world.probe.answer = Exception("401")
    response = await world.call("POST", "/manual-connect", MANUAL)
    assert (response.status_code, body_of(response)["code"]) == (400, "PROBE_UNKNOWN")
    assert await world.connections() == []

  async def test_names_the_firewall_in_both_languages(self, world: World) -> None:
    world.probe.answer = WooCommerceApiError("WooCommerce API 403", 403, STORE_FIREWALL_CODE, {"bodyKind": "html"})
    response = await world.call("POST", "/manual-connect", MANUAL)
    body = body_of(response)
    assert (response.status_code, body["code"]) == (400, "PROBE_FIREWALL")
    assert "brandvägg" in body["error"]
    assert "firewall" in body["error_en"]
    assert "cs_y" not in json.dumps(body)
    _message, fields = world.log.calls["warn"][0]
    assert (fields["kind"], fields["bodyKind"]) == ("firewall", "html")

  async def test_409_when_the_store_is_connected_to_another_company(self, world: World) -> None:
    await world.connect(company_id=await make_company(world.session, world.user, name="Annan AB"))
    response = await world.call("POST", "/manual-connect", MANUAL)
    assert (response.status_code, body_of(response)["error"]) == (409, "Butiken är redan ansluten till ett företag.")
    assert await world.connections() == []

  async def test_verifies_encrypts_and_activates_on_the_happy_path(self, world: World) -> None:
    response = await world.call("POST", "/manual-connect", {**MANUAL, "company_id": str(uuid4()), "user_id": str(uuid4())})
    assert response.status_code == 200
    # Scoped to the authenticated context, never to anything in the body.
    [stored] = await world.connections()
    assert stored["user_id"] == world.user.id
    assert body_of(response) == {"success": True, "connection_id": str(stored["id"])}
    assert (stored["status"], stored["transaction_sync_enabled"]) == ("active", True)
    # Keys typed in under a session count as the browser confirmation the activation CHECK requires, and the order cursor starts
    # at the connection moment (#2631).
    assert stored["connected_at"] is not None
    assert stored["browser_confirmed_at"] == stored["last_order_synced_at"] == stored["connected_at"]
    assert (stored["store_name"], stored["currency"], stored["prices_include_tax"], stored["wc_version"]) == ("Testbutiken", "SEK", True, "9.9.5")
    assert world.probe.last[0] == WooCredentials(STORE, "ck_x", "cs_y")
    # Secrets never stored in plaintext, and they decrypt back.
    assert "ck_x" not in stored["consumer_key_encrypted"]
    assert decrypt_credential(stored["consumer_key_encrypted"]) == "ck_x"
    assert decrypt_credential(stored["consumer_secret_encrypted"]) == "cs_y"
    payload = {"connectionId": str(stored["id"]), "storeUrl": STORE, "userId": str(world.user.id), "companyId": str(world.company)}
    assert world.emit.wire() == [{"type": "woocommerce.connected", "payload": payload}]

  async def test_a_failed_event_does_not_block_the_connect(self, world: World) -> None:
    world.emit.error = Exception("bus down")
    assert (await world.call("POST", "/manual-connect", MANUAL)).status_code == 200
    assert len(await world.connections()) == 1


class TestSync:
  async def test_returns_404_without_an_active_connection(self, world: World) -> None:
    await world.connect(company_id=await make_company(world.session, world.user, name="Annan AB"))
    response = await world.call("POST", "/sync")
    assert (response.status_code, body_of(response)["error"]) == (404, "Ingen ansluten WooCommerce-butik.")
    assert world.sync.calls == []

  async def test_runs_the_sync_and_returns_the_summary(self, world: World) -> None:
    connection = await world.connect()
    world.sync.answer = WooCommerceSyncSummary(fetched=3, refunds_fetched=1, inserted=4)
    response = await world.call("POST", "/sync")
    assert response.status_code == 200
    assert body_of(response)["transactions"] == {
      "fetched": 3,
      "refundsFetched": 1,
      "inserted": 4,
      "updated": 0,
      "unchanged": 0,
      "removed": 0,
      "frozenFlagged": 0,
      "crossMarked": 0,
      "unknownCurrency": 0,
      "errors": 0,
    }
    # The sync reads the credentials off the row.
    session, synced = world.sync.last
    assert session is world.session
    assert (synced["id"], synced["company_id"]) == (str(connection), str(world.company))
    assert decrypt_credential(synced["consumer_secret_encrypted"]) == "cs_y"


class TestBackfill:
  @pytest.mark.parametrize("start", [None, "igar", "2026-02-31", "3000-01-01", "1990-01-01"])
  async def test_rejects_a_date_it_cannot_honour_with_400(self, world: World, start: str | None) -> None:
    await world.connect()
    assert (await world.call("POST", "/backfill", {} if start is None else {"from": start})).status_code == 400
    assert world.sync.calls == []

  async def test_returns_404_without_an_active_connection(self, world: World) -> None:
    assert (await world.call("POST", "/backfill", {"from": "2026-01-01"})).status_code == 404
    assert world.sync.calls == []

  async def test_refuses_to_guess_the_store_when_several_are_connected(self, world: World) -> None:
    await world.connect()
    await world.connect(store_url="https://b.example.se")
    assert (await world.call("POST", "/backfill", {"from": "2026-01-01"})).status_code == 400
    assert world.sync.calls == []

  async def test_moves_the_named_stores_cursor_and_syncs_from_there(self, world: World) -> None:
    connection = await world.connect()
    other = await world.connect(store_url="https://b.example.se")
    world.sync.answer = WooCommerceSyncSummary(fetched=4, inserted=4)
    response = await world.call("POST", "/backfill", {"from": "2026-01-01", "connection_id": str(connection)})
    assert response.status_code == 200
    body = body_of(response)
    assert (body["from"], body["connection_id"], body["transactions"]["inserted"]) == ("2026-01-01T00:00:00.000Z", str(connection), 4)
    assert (await world.stored(connection))["last_order_synced_at"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert (await world.stored(other))["last_order_synced_at"] == datetime(2026, 9, 14, tzinfo=UTC)
    # The sync must see the moved cursor, not the stored one.
    assert world.sync.last[1]["last_order_synced_at"] == "2026-01-01T00:00:00.000Z"


class TestTransactionSyncToggle:
  async def test_rejects_a_non_boolean_enabled_with_400(self, world: World) -> None:
    assert (await world.call("POST", "/transaction-sync", {"enabled": "yes"})).status_code == 400

  async def test_persists_the_toggle_for_the_active_connection(self, world: World) -> None:
    connection = await world.connect(transaction_sync_enabled=True)
    assert (await world.call("POST", "/transaction-sync", {"enabled": False})).status_code == 200
    assert (await world.stored(connection))["transaction_sync_enabled"] is False


class TestDisconnect:
  async def test_returns_404_when_no_connection_exists(self, world: World) -> None:
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 404

  async def test_revokes_never_deletes_drops_the_keys_and_emits_the_audit_event(self, world: World) -> None:
    connection = await world.connect(oauth_state=uuid4())
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 200
    stored = await world.stored(connection)
    assert stored["status"] == "revoked"
    assert (stored["oauth_state"], stored["consumer_key_encrypted"], stored["consumer_secret_encrypted"]) == (None, None, None)
    [emitted] = world.emit.wire()
    assert emitted["type"] == "woocommerce.disconnected"
    assert (emitted["payload"]["storeUrl"], emitted["payload"]["reason"]) == (STORE, "user")


async def test_the_extension_serves_the_eight_routes_under_its_catalog_id() -> None:
  assert (extension.woocommerce_extension.id, extension.woocommerce_extension.name) == ("woocommerce", "WooCommerce")
  assert [(r.method, r.path) for r in extension.woocommerce_extension.api_routes or []] == [
    ("GET", "/status"),
    ("POST", "/connect"),
    ("POST", "/manual-connect"),
    ("POST", "/verify-store"),
    ("POST", "/sync"),
    ("POST", "/backfill"),
    ("POST", "/transaction-sync"),
    ("DELETE", "/disconnect"),
  ]
