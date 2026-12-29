"""The company, its WooCommerce connections and one call of a registered WooCommerce route, for the route tests
(webshops.api.03). The connections are real rows; the store probe, the sync, the capability check and the rate limiter are the
doubles."""

import dataclasses
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth.rate_limit_http import RateLimitResult
from api.common.db import DBContext, as_service, set_session_context
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.enable_banking_harness import RecordingEmit, RecordingLog, make_ctx, make_request
from api.tests.ledger.owner_fakes import fake_if_stubbed, guard_sandbox
from api.tests.webshops.conftest import APP, insert, row
from api.transactions import feed_connector_routes
from api.woocommerce import api_client, extension, order_sync
from api.woocommerce.api_client import WooStoreInfo
from api.woocommerce.credentials import encrypt_credential
from api.woocommerce.order_sync import WooCommerceSyncSummary
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

STORE = "https://shop.example.se"
CURSOR = datetime(2026, 9, 14, tzinfo=UTC)
TABLE = "woocommerce_connections"
KEY = "ck_0123456789abcdef0123456789abcdef01a2b3c4"
"""What WooCommerce mints; its admin lists the key as "***1a2b3c4"."""


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.log: RecordingLog
    self.emit: RecordingEmit
    ctx, self.log, self.emit = make_ctx(session, company, user.id)
    self.ctx = dataclasses.replace(ctx, extension_id="woocommerce")
    self.capability = AsyncSpy(None)
    self.rate_limit = AsyncSpy(RateLimitResult(ok=True))
    self.probe = AsyncSpy(WooStoreInfo(name="Testbutiken", currency="SEK", prices_include_tax=True, wc_version="9.9.5"))
    self.sync = AsyncSpy(WooCommerceSyncSummary())
    for module in (extension, feed_connector_routes):
      monkeypatch.setattr(module, "require_capability", self.capability)
      monkeypatch.setattr(module, "check_rate_limit", self.rate_limit)
    monkeypatch.setattr(api_client, "test_connection_and_fetch_store_info", self.probe)
    monkeypatch.setattr(order_sync, "sync_woocommerce_orders", self.sync)
    monkeypatch.setattr(settings, "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY", "test-key")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP)
    fake_if_stubbed(monkeypatch, onboarding_service, "guard_sandbox", guard_sandbox)
    fake_if_stubbed(monkeypatch, onboarding_service, "sandbox_blocked_response", lambda: JSONResponse({"error": "sandlåda", "sandbox_blocked": True}, 403))

  async def sign_in(self) -> None:
    """The database context every request of the caller runs in: the guard triggers see an end user."""
    await set_session_context(self.session, DBContext(user_id=self.user.id, company_id=self.company, actor_type="user"))

  async def connect(self, **columns: Any) -> UUID:
    """An active connection, unless `columns` say otherwise."""
    values = {
      "company_id": self.company,
      "user_id": self.user.id,
      "store_url": STORE,
      "status": "active",
      "consumer_key_encrypted": encrypt_credential("ck_x"),
      "consumer_secret_encrypted": encrypt_credential("cs_y"),
      "browser_confirmed_at": CURSOR,
      "connected_at": CURSOR,
      "last_order_synced_at": CURSOR,
      **columns,
    }
    # Only the server writes an active or confirmed row, as in the routes.
    async with as_service(self.session):
      return await insert(self.session, TABLE, **values)

  async def attempt(self, status: str, **columns: Any) -> UUID:
    """A connect attempt that holds no keys."""
    bare = dict.fromkeys(("consumer_key_encrypted", "consumer_secret_encrypted", "browser_confirmed_at", "connected_at", "last_order_synced_at"))
    return await self.connect(**{**bare, "status": status, **columns})

  async def staged(self, **columns: Any) -> UUID:
    """The pending row the callback left: keys staged, started by the caller just now."""
    keys = {"consumer_key_encrypted": encrypt_credential(KEY), "consumer_secret_encrypted": encrypt_credential("cs_y")}
    return await self.attempt(**{"status": "pending", **keys, "oauth_state": uuid4(), "created_at": datetime.now(UTC), **columns})

  async def stored(self, connection_id: UUID) -> dict[str, Any]:
    return await row(self.session, TABLE, connection_id)

  async def connections(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text(f"SELECT * FROM {TABLE} WHERE company_id = :c ORDER BY created_at"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]

  async def make_sandbox(self) -> None:
    values = {"u": self.user.id, "c": self.company}
    async with as_service(self.session):
      await self.session.execute(text("INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)"), values)

  async def call(self, method: str, path: str, body: Any = None, *, request: Request | None = None) -> Response:
    route = next((r for r in extension.woocommerce_extension.api_routes or [] if (r.method, r.path) == (method, path)), None)
    assert route is not None, f"{method} {path} must be registered"
    return await route.handler(request or make_request(method, path, body, raw=b"" if body is None else None), self.ctx)
