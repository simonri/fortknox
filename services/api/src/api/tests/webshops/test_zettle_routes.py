"""Port of src/extensions/general/zettle/__tests__/api-routes.test.ts.

The TS queued Supabase answers; here the connections are real rows, read back after the call. Zettle, the sync, the capability check
and the rate limiter are the doubles."""

import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import pytest
from api.accounts.ops import DbResult
from api.auth.rate_limit_http import RateLimitResult
from api.common.route_context import request_user
from api.companies import service as companies_service
from api.integrations.loader import FIRST_PARTY_ENTRY_POINTS
from api.integrations.registry import extension_registry
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.enable_banking_harness import RecordingEmit, RecordingLog, body_of, make_ctx, make_request
from api.tests.invoicing.conftest import upsert_settings
from api.tests.ledger.owner_fakes import fake_if_stubbed, guard_sandbox
from api.tests.webshops.conftest import APP, BRAND_HOST, insert, row
from api.transactions import feed_connector_routes
from api.zettle import extension, oauth, order_sync
from api.zettle.credentials import encrypt_credential
from api.zettle.oauth import ZettleTokenPair
from api.zettle.order_sync import ZettleSyncSummary
from api.zettle.repository import ZettleRepository
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

pytestmark = pytest.mark.asyncio

CURSOR = datetime(2026, 9, 14, tzinfo=UTC)
TABLE = "zettle_connections"


class World:
  """The company, its connections, and one call of a registered Zettle route."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.log: RecordingLog
    self.emit: RecordingEmit
    ctx, self.log, self.emit = make_ctx(session, company, user.id)
    self.ctx = dataclasses.replace(ctx, extension_id="zettle")
    self.capability = AsyncSpy(None)
    self.limit = AsyncSpy(RateLimitResult(ok=True))
    self.sync = AsyncSpy(ZettleSyncSummary())
    self.refresh = AsyncSpy(ZettleTokenPair(access_token="access-1", refresh_token="refresh-2", expires_in=7200))
    self.disconnect = AsyncSpy(None)
    for module in (extension, feed_connector_routes):
      monkeypatch.setattr(module, "require_capability", self.capability)
      monkeypatch.setattr(module, "check_rate_limit", self.limit)
    monkeypatch.setattr(order_sync, "sync_zettle_purchases", self.sync)
    # Never reach Zettle from a test: the remote revoke is observed, not run.
    monkeypatch.setattr(oauth, "refresh_access_token", self.refresh)
    monkeypatch.setattr(oauth, "disconnect_application", self.disconnect)
    monkeypatch.setattr(settings, "ZETTLE_CLIENT_ID", "cid")
    monkeypatch.setattr(settings, "ZETTLE_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(settings, "ZETTLE_CREDENTIALS_ENCRYPTION_KEY", "test-key")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP)
    fake_if_stubbed(monkeypatch, onboarding_service, "guard_sandbox", guard_sandbox)
    fake_if_stubbed(monkeypatch, onboarding_service, "sandbox_blocked_response", lambda: JSONResponse({"error": "sandlåda", "sandbox_blocked": True}, 403))

  async def connect(self, **columns: Any) -> UUID:
    values = {
      "company_id": self.company,
      "user_id": self.user.id,
      "status": "active",
      "organization_uuid": "org-1",
      "refresh_token_encrypted": encrypt_credential("plain-refresh"),
      "connected_at": CURSOR,
      "last_order_synced_at": CURSOR,
      **columns,
    }
    return await insert(self.session, TABLE, **values)

  async def stored(self, connection_id: UUID) -> dict[str, Any]:
    return await row(self.session, TABLE, connection_id)

  async def connections(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text(f"SELECT * FROM {TABLE} WHERE company_id = :c ORDER BY status, id"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]

  async def call(self, method: str, path: str, body: Any = None, *, headers: dict[str, str] | None = None) -> Response:
    route = next((r for r in extension.zettle_extension.api_routes or [] if (r.method, r.path) == (method, path)), None)
    assert route is not None, f"{method} {path} must be registered"
    return await route.handler(make_request(method, path, body, raw=b"" if body is None else None, headers=headers), self.ctx)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, company, user, monkeypatch)


async def test_the_registration() -> None:
  ext = extension.zettle_extension
  assert (ext.id, ext.name, ext.version, ext.sector) == ("zettle", "Zettle", "1.0.0", "general")
  assert FIRST_PARTY_ENTRY_POINTS["zettle"] == "api.zettle.extension:zettle_extension"


@pytest.fixture
def zettle_registered() -> Iterator[None]:
  """zettle in the extension registry for the case that goes through the /extensions/ext dispatcher: the core-only run
  (FORTKNOX_INTEGRATIONS_ENABLED empty) does not load it."""
  if extension_registry.get("zettle") is not None:
    yield
    return
  extension_registry.register(extension.zettle_extension)
  try:
    yield
  finally:
    extension_registry.unregister("zettle")


@pytest.mark.usefixtures("zettle_registered")
async def test_the_dispatcher_refuses_an_unauthenticated_call(world: World, app: FastAPI) -> None:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
      assert (await anonymous.post("/extensions/ext/zettle/connect")).status_code == 401
  finally:
    app.dependency_overrides[request_user] = override


async def test_status_returns_configured_and_the_connection(world: World) -> None:
  connection = await world.connect(currency="SEK", transaction_sync_enabled=True)
  response = await world.call("GET", "/status")
  assert response.status_code == 200
  body = body_of(response)
  assert body["configured"] is True
  assert (body["connection"]["id"], body["connection"]["organization_uuid"]) == (str(connection), "org-1")
  assert "refresh_token_encrypted" not in body["connection"]


class TestConnect:
  async def test_stages_pending_and_returns_the_authorize_url(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # The page is on the brand's domain; its call goes to the API's host.
    monkeypatch.setattr(companies_service, "resolve_brand_by_host", AsyncSpy(SimpleNamespace(domain=BRAND_HOST)))
    response = await world.call("POST", "/connect", headers={"accept": "application/json", "origin": f"https://{BRAND_HOST}"})
    assert response.status_code == 200
    url = urlsplit(body_of(response)["url"])
    query = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://oauth.zettle.com/authorize"
    assert (query["client_id"], query["scope"]) == (["cid"], ["READ:PURCHASE READ:USERINFO"])
    [pending] = await world.connections()
    # The validated brand/app origin is frozen on the pending row so the callback can send the browser back to the domain it started
    # on.
    assert (pending["status"], pending["oauth_state"], pending["return_origin"]) == ("pending", query["state"][0], f"https://{BRAND_HOST}")
    assert pending["user_id"] == world.user.id
    assert world.capability.last[1:] == (str(world.company), "zettle_sync")
    assert world.limit.calls[-1][1] == {"prefix": "zettle:connect", "identifier": str(world.user.id), "max_requests": 10, "window_ms": 60_000}

  async def test_invalidates_a_prior_pending_row_before_staging_a_new_one(self, world: World) -> None:
    abandoned = await world.connect(status="pending", oauth_state="first", organization_uuid=None, refresh_token_encrypted=None)
    assert (await world.call("POST", "/connect")).status_code == 200
    # The abandoned oauth_state is unusable, so a late callback for the first flow cannot activate that row.
    stored = await world.stored(abandoned)
    assert (stored["status"], stored["oauth_state"], stored["error_message"]) == ("error", None, "Ersatt av ny anslutning")
    assert [c["status"] for c in await world.connections()] == ["error", "pending"]

  async def test_refuses_when_the_capability_is_blocked(self, world: World) -> None:
    world.capability.answer = JSONResponse({"capability_blocked": True}, 403)
    assert (await world.call("POST", "/connect")).status_code == 403
    assert await world.connections() == []

  async def test_blocks_sandbox_users_and_companies(self, world: World) -> None:
    await upsert_settings(world.session, world.company, world.user.id, is_sandbox=True)
    assert body_of(await world.call("POST", "/connect"))["sandbox_blocked"] is True
    world.ctx = dataclasses.replace(world.ctx, is_anonymous=True)
    assert body_of(await world.call("POST", "/connect"))["sandbox_blocked"] is True
    assert world.capability.calls == []

  async def test_answers_the_rate_limiter(self, world: World) -> None:
    world.limit.answer = RateLimitResult(ok=False, response=JSONResponse({"error": "slow down"}, 429))
    assert (await world.call("POST", "/connect")).status_code == 429

  async def test_503_when_not_configured(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ZETTLE_CLIENT_SECRET", "")
    response = await world.call("POST", "/connect")
    assert response.status_code == 503
    assert body_of(response)["error"] == "Zettle-integrationen är inte konfigurerad på den här installationen."

  async def test_409_when_an_active_connection_exists(self, world: World) -> None:
    await world.connect()
    response = await world.call("POST", "/connect")
    assert response.status_code == 409
    assert body_of(response)["error"] == "Företaget har redan ett anslutet Zettle-konto. Koppla från det först."

  async def test_500_when_the_pending_row_cannot_be_stored(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ZettleRepository, "create_pending", AsyncSpy(DbResult([], DBAPIError("INSERT", None, Exception("boom")))))
    response = await world.call("POST", "/connect")
    assert response.status_code == 500
    assert body_of(response)["error"] == "Kunde inte starta anslutningen. Försök igen."
    assert world.log.calls["error"][0][0] == "[zettle] Failed to create pending connection"


class TestBackfill:
  @pytest.mark.parametrize("start", [None, "igar", "2026-02-31", "3000-01-01", "1990-01-01"])
  async def test_rejects_a_date_it_cannot_honour(self, world: World, start: str | None) -> None:
    await world.connect()
    assert (await world.call("POST", "/backfill", {} if start is None else {"from": start})).status_code == 400
    assert world.sync.calls == []

  async def test_404_without_an_active_connection(self, world: World) -> None:
    response = await world.call("POST", "/backfill", {"from": "2026-01-01"})
    assert response.status_code == 404
    assert body_of(response)["error"] == "Inget anslutet Zettle-konto."
    assert world.sync.calls == []

  async def test_moves_the_cursor_to_the_chosen_date_and_syncs_from_there(self, world: World) -> None:
    connection = await world.connect()
    world.sync.answer = ZettleSyncSummary(fetched=4, inserted=4)
    response = await world.call("POST", "/backfill", {"from": "2026-01-01"})
    assert response.status_code == 200
    body = body_of(response)
    assert (body["from"], body["transactions"]["inserted"]) == ("2026-01-01T00:00:00.000Z", 4)
    assert (await world.stored(connection))["last_order_synced_at"] == datetime(2026, 1, 1, tzinfo=UTC)
    # The sync must see the moved cursor, not the stored one, and the token it authenticates with.
    synced = world.sync.last[1]
    assert synced["last_order_synced_at"] == "2026-01-01T00:00:00.000Z"
    assert synced["refresh_token_encrypted"]

  async def test_restores_the_cursor_when_another_run_holds_the_claim(self, world: World) -> None:
    connection = await world.connect()
    world.sync.answer = ZettleSyncSummary(locked=True)
    assert (await world.call("POST", "/backfill", {"from": "2026-01-01"})).status_code == 409
    assert (await world.stored(connection))["last_order_synced_at"] == CURSOR


class TestSync:
  async def test_calls_the_purchase_sync(self, world: World) -> None:
    connection = await world.connect()
    world.sync.answer = ZettleSyncSummary(fetched=1, inserted=1)
    response = await world.call("POST", "/sync")
    assert response.status_code == 200
    assert body_of(response)["transactions"] == {
      "fetched": 1,
      "refundsFetched": 0,
      "inserted": 1,
      "updated": 0,
      "unchanged": 0,
      "frozenFlagged": 0,
      "crossMarked": 0,
      "errors": 0,
      "needsReview": 0,
      "skippedUnsupported": 0,
    }
    assert world.sync.last[1]["id"] == str(connection)

  async def test_404_without_an_active_connection(self, world: World) -> None:
    assert (await world.call("POST", "/sync")).status_code == 404
    assert world.sync.calls == []


class TestDisconnect:
  async def test_404_when_the_company_has_no_connection(self, world: World) -> None:
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 404
    assert world.disconnect.calls == []

  async def test_revokes_at_zettle_with_the_stored_token_then_locally(self, world: World) -> None:
    connection = await world.connect(oauth_state="left")
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 200
    # The route swallows a remote-revoke failure; the happy path must not hit it.
    assert world.log.calls["warn"] == []
    assert world.refresh.last == ("plain-refresh",)
    assert world.disconnect.last == ("access-1",)
    stored = await world.stored(connection)
    assert (stored["status"], stored["refresh_token_encrypted"], stored["oauth_state"]) == ("revoked", None, None)
    [emitted] = world.emit.wire()
    assert emitted["type"] == "zettle.disconnected"
    assert (emitted["payload"]["organizationUuid"], emitted["payload"]["reason"]) == ("org-1", "user")

  async def test_a_failed_remote_revoke_does_not_stop_the_local_one(self, world: World) -> None:
    connection = await world.connect()
    world.refresh.answer = oauth.ZettleOAuthError("Zettle token exchange failed: 400", 400)
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 200
    assert (await world.stored(connection))["status"] == "revoked"
    assert world.disconnect.calls == []
    assert len(world.log.calls["warn"]) == 1
