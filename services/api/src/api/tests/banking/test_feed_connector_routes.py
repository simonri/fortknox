"""Port of src/lib/feed-sync/__tests__/connector-routes.test.ts (22): the shared routes of the cursor-based connector feeds.
The TS queued every answer of a fake `feed_connections` table; here the connections are real shopify_connections and
woocommerce_connections rows (WooCommerce where a case needs several active ones), so an update is read back from its row."""

import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth.rate_limit_http import RateLimitResult
from api.companies.entitlement_keys import CAPABILITY
from api.events.types import ShopifyDisconnected
from api.models.base import Model
from api.models.user import User
from api.models.webshops import ShopifyConnection, WoocommerceConnection
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.enable_banking_harness import body_of, make_ctx, make_request
from api.tests.tenancy.conftest import make_company
from api.transactions import feed_connector_routes as routes
from api.transactions.feed_connector_routes import FeedConnectorSpec, FeedDisconnectSpec
from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

pytestmark = pytest.mark.asyncio

CURSOR = datetime(2026, 9, 1, tzinfo=UTC)
CONNECTED = datetime(2026, 11, 1, 10, tzinfo=UTC)
TOO_LARGE = "Historiken hos Stripe är för stor för att hämtas automatiskt. Supporten har fått veta det."
"""What a sync raises when no run can get through (the Stripe feed's status)."""


def spec(**overrides: Any) -> FeedConnectorSpec:
  base = FeedConnectorSpec(
    extension_id="shopify",
    model=ShopifyConnection,
    capability=CAPABILITY.shopify_sync,
    cursor_column="last_order_synced_at",
    max_backfill_years=3,
    settlement_accounts=("1686",),
    not_connected_message="Ingen anslutning.",
    status_columns=("id", "status", "connected_at"),
    is_configured=lambda: True,
    sync=AsyncSpy({"fetched": 2}),
    disconnect=FeedDisconnectSpec(
      columns=("shop_domain",),
      clear_columns=("client_secret_encrypted",),
      event_type=ShopifyDisconnected,
      event_identity=lambda c: {"shop_domain": c["shop_domain"]},
    ),
  )
  return dataclasses.replace(base, **overrides)


class World:
  """The company, its connections and one call of a route's handler."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.ctx, self.log, self.emit = make_ctx(session, company, user.id)

  async def connect(self, model: type[Model] = ShopifyConnection, *, company: UUID | None = None, **columns: Any) -> str:
    identity: dict[str, Any] = {"shop_domain": f"{uuid4()}.example"}
    if model is WoocommerceConnection:
      # An active store needs its keys and the browser's confirmation (woocommerce_connections_active_requires_both_signals).
      identity = {
        "store_url": f"https://{uuid4()}.example",
        "consumer_key_encrypted": "k",
        "consumer_secret_encrypted": "s",
        "browser_confirmed_at": CONNECTED,
      }
    values = {
      "id": uuid4(),
      "company_id": company or self.company,
      "user_id": self.user.id,
      "status": "active",
      "last_order_synced_at": CURSOR,
      **identity,
      **columns,
    }
    await self.session.execute(insert(model), [values])
    return str(values["id"])

  async def call(self, route: Callable[[FeedConnectorSpec], Any], s: FeedConnectorSpec, body: Any = None) -> Response:
    definition = route(s)
    raw = b"" if body is None else None
    return await definition.handler(make_request(definition.method, definition.path, body, raw=raw), self.ctx)

  async def row(self, connection_id: str, model: type[Model] = ShopifyConnection) -> dict[str, Any]:
    table: Any = model.__table__
    return dict((await self.session.execute(select(table).where(table.c.id == UUID(connection_id)))).mappings().one())


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


@pytest.fixture(autouse=True)
def covered(monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
  """requireCapability and checkRateLimit allow; ledgerCoveredThrough answers that the books hold nothing."""
  monkeypatch.setattr(routes, "require_capability", AsyncSpy(None))
  monkeypatch.setattr(routes, "check_rate_limit", AsyncSpy(RateLimitResult(ok=True)))
  spy = AsyncSpy(None)
  monkeypatch.setattr(routes, "ledger_covered_through", spy)
  return spy


async def test_serves_the_five_shared_routes() -> None:
  assert [f"{r.method} {r.path}" for r in routes.feed_connector_routes(spec())] == [
    "GET /status",
    "POST /sync",
    "POST /backfill",
    "POST /transaction-sync",
    "DELETE /disconnect",
  ]


class TestStatus:
  async def connection(self, world: World) -> Any:
    return body_of(await world.call(routes.feed_status_route, spec()))["connection"]

  async def test_shows_the_active_connection_over_the_failed_attempts_before_it(self, world: World) -> None:
    await world.connect(status="error", created_at=datetime(2026, 11, 2, tzinfo=UTC))
    live = await world.connect(connected_at=CONNECTED, created_at=datetime(2026, 11, 1, tzinfo=UTC))
    connection = await self.connection(world)
    assert connection["id"] == live
    # Only the columns safe for the browser.
    assert list(connection) == ["id", "status", "connected_at"]

  async def test_shows_a_disconnected_connection_so_the_panel_can_say_so(self, world: World) -> None:
    gone = await world.connect(status="revoked", connected_at=CONNECTED)
    assert (await self.connection(world))["id"] == gone

  async def test_does_not_bring_back_a_failed_attempt_the_user_removed(self, world: World) -> None:
    await world.connect(status="revoked", created_at=datetime(2026, 11, 2, tzinfo=UTC))
    await world.connect(status="error", created_at=datetime(2026, 11, 1, tzinfo=UTC))
    assert await self.connection(world) is None

  async def test_never_shows_another_company_s_connection(self, world: World) -> None:
    other = await make_company(world.session, world.user, name="Annat AB", active=False)
    await world.connect(company=other)
    assert await self.connection(world) is None


class TestSync:
  async def test_answers_409_when_every_connection_lost_the_sync_lock_so_nothing_ran(self, world: World) -> None:
    await world.connect()
    res = await world.call(routes.feed_sync_route, spec(sync=AsyncSpy({"fetched": 0, "locked": True})))
    assert res.status_code == 409

  async def test_runs_every_active_connection_and_reports_each_one(self, world: World) -> None:
    second = await world.connect(WoocommerceConnection)
    first = await world.connect(WoocommerceConnection, last_order_synced_at=None)
    await world.connect(WoocommerceConnection, status="error")
    sync = AsyncSpy({"fetched": 2})
    res = await world.call(routes.feed_sync_route, spec(model=WoocommerceConnection, sync=sync))
    assert res.status_code == 200
    body = body_of(res)
    # The one never synced first.
    assert [r["connection_id"] for r in body["results"]] == [first, second]
    assert body["skipped"] == 0
    assert body["transactions"] == {"fetched": 2}
    assert sync.calls[0][0][0] is world.session
    assert isinstance(sync.calls[0][0][2], float)

  async def test_runs_only_the_connection_named(self, world: World) -> None:
    await world.connect(WoocommerceConnection)
    named = await world.connect(WoocommerceConnection)
    s = spec(model=WoocommerceConnection)
    assert [r["connection_id"] for r in body_of(await world.call(routes.feed_sync_route, s, {"connection_id": named}))["results"]] == [named]
    assert (await world.call(routes.feed_sync_route, s, {"connection_id": "not-a-uuid"})).status_code == 404

  async def test_skips_the_connections_the_budget_did_not_reach(self, world: World) -> None:
    await world.connect()
    body = body_of(await world.call(routes.feed_sync_route, spec(manual_sync_budget_ms=0)))
    assert (body["results"], body["skipped"], body["transactions"]) == ([], 1, None)

  async def test_runs_without_a_deadline_when_the_connector_opts_out_of_the_budget(self, world: World) -> None:
    await world.connect()
    sync = AsyncSpy({"fetched": 2})
    await world.call(routes.feed_sync_route, spec(sync=sync, manual_sync_budget_ms=None))
    assert sync.last[2] is None

  async def test_answers_404_with_the_connector_copy_when_nothing_is_connected(self, world: World) -> None:
    res = await world.call(routes.feed_sync_route, spec())
    assert res.status_code == 404
    assert body_of(res)["error"] == "Ingen anslutning."

  async def test_answers_the_swedish_sentence_a_sync_failed_with(self, world: World) -> None:
    await world.connect()
    res = await world.call(routes.feed_sync_route, spec(sync=AsyncSpy(RuntimeError(TOO_LARGE))))
    assert res.status_code == 502
    assert body_of(res)["error"] == TOO_LARGE
    # A provider's own English still reads as the generic sentence.
    english = await world.call(routes.feed_sync_route, spec(sync=AsyncSpy(RuntimeError("upstream exploded"))))
    assert body_of(english)["error"] == "Synkroniseringen misslyckades. Försök igen."

  async def test_a_database_error_in_the_sync_leaves_the_session_usable(self, world: World) -> None:
    await world.connect()

    async def broken(session: AsyncSession, _connection: Any, _deadline: Any) -> dict[str, Any]:
      await session.execute(text("SELECT 1 / 0"))
      return {}

    assert (await world.call(routes.feed_sync_route, spec(sync=broken))).status_code == 502
    assert (await world.session.execute(text("SELECT 1"))).scalar() == 1


class TestBackfill:
  async def test_puts_the_cursor_back_and_answers_409_when_another_run_holds_the_lock(self, world: World) -> None:
    connection = await world.connect(error_message="Fel")
    during: list[dict[str, Any]] = []

    async def locked(_session: AsyncSession, _connection: Any, _deadline: Any) -> dict[str, Any]:
      during.append(await world.row(connection))
      return {"fetched": 0, "locked": True}

    res = await world.call(routes.feed_backfill_route, spec(sync=locked), {"from": "2026-01-01"})
    assert res.status_code == 409
    assert during[0]["last_order_synced_at"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert during[0]["error_message"] is None
    assert (await world.row(connection))["last_order_synced_at"] == CURSOR

  async def test_refuses_to_guess_between_several_active_connections(self, world: World) -> None:
    await world.connect(WoocommerceConnection)
    await world.connect(WoocommerceConnection)
    sync = AsyncSpy({"fetched": 2})
    res = await world.call(routes.feed_backfill_route, spec(model=WoocommerceConnection, sync=sync), {"from": "2026-01-01"})
    assert res.status_code == 400
    assert sync.calls == []

  async def test_syncs_from_the_chosen_date(self, world: World, covered: AsyncSpy) -> None:
    connection = await world.connect()
    sync = AsyncSpy({"fetched": 2})
    res = await world.call(routes.feed_backfill_route, spec(sync=sync), {"from": "2026-01-01"})
    assert res.status_code == 200
    assert sync.last[1]["last_order_synced_at"] == "2026-01-01T00:00:00.000Z"
    assert covered.last == (world.session, str(world.company), ("1686",), "2026-01-01")
    assert body_of(res) == {
      "success": True,
      "from": "2026-01-01T00:00:00.000Z",
      "booked_through": None,
      "connection_id": connection,
      "transactions": {"fetched": 2},
    }

  async def test_answers_the_swedish_sentence_the_sync_failed_with(self, world: World) -> None:
    connection = await world.connect()
    res = await world.call(routes.feed_backfill_route, spec(sync=AsyncSpy(RuntimeError(TOO_LARGE))), {"from": "2026-01-01"})
    assert res.status_code == 502
    assert body_of(res)["error"] == TOO_LARGE
    # The cursor stays at the chosen date: the next run resumes the backfill.
    assert (await world.row(connection))["last_order_synced_at"] == datetime(2026, 1, 1, tzinfo=UTC)

  async def test_starts_after_the_days_the_books_already_hold_never_inside_them(self, world: World, covered: AsyncSpy) -> None:
    # A hand-entered samlingsverifikat on 1686 covers 1-17 October; the user asked from the 17th to catch one payment of the 18th.
    covered.answer = "2026-10-17"
    connection = await world.connect()
    sync = AsyncSpy({"fetched": 2})
    s = spec(sync=sync, backfill_cursor=lambda day: f"{day}T03:00:00.000Z")
    res = await world.call(routes.feed_backfill_route, s, {"from": "2026-10-17"})
    assert res.status_code == 200
    assert (await world.row(connection))["last_order_synced_at"] == datetime(2026, 10, 18, 3, tzinfo=UTC)
    assert sync.last[1]["last_order_synced_at"] == "2026-10-18T03:00:00.000Z"
    body = body_of(res)
    assert body["from"] == "2026-10-18T03:00:00.000Z"
    assert body["booked_through"] == "2026-10-17"

  async def test_reaches_into_booked_days_only_when_the_caller_says_include_booked(self, world: World, covered: AsyncSpy) -> None:
    covered.answer = "2026-10-17"
    await world.connect()
    sync = AsyncSpy({"fetched": 2})
    res = await world.call(routes.feed_backfill_route, spec(sync=sync), {"from": "2026-10-01", "include_booked": True})
    assert res.status_code == 200
    assert covered.calls == []
    assert sync.last[1]["last_order_synced_at"] == "2026-10-01T00:00:00.000Z"
    assert body_of(res)["booked_through"] is None

  async def test_leaves_the_cursor_alone_when_the_books_already_hold_every_day_asked_for(self, world: World, covered: AsyncSpy) -> None:
    covered.answer = "2999-12-31"
    connection = await world.connect(error_message="Fel")
    sync = AsyncSpy({"fetched": 2})
    res = await world.call(routes.feed_backfill_route, spec(sync=sync), {"from": "2026-10-01"})
    assert res.status_code == 200
    row = await world.row(connection)
    assert (row["last_order_synced_at"], row["error_message"]) == (CURSOR, "Fel")
    # An ordinary sync from where the feed stands.
    assert datetime.fromisoformat(sync.last[1]["last_order_synced_at"]) == CURSOR
    body = body_of(res)
    assert body["from"] is None
    assert body["booked_through"] == "2999-12-31"

  async def test_moves_nothing_when_the_books_cannot_be_read(self, world: World, covered: AsyncSpy) -> None:
    covered.answer = RuntimeError("statement timeout")
    connection = await world.connect()
    sync = AsyncSpy({"fetched": 2})
    res = await world.call(routes.feed_backfill_route, spec(sync=sync), {"from": "2026-10-01"})
    assert res.status_code == 500
    assert (await world.row(connection))["last_order_synced_at"] == CURSOR
    assert sync.calls == []

  async def test_lets_a_connector_say_where_the_chosen_day_starts(self, world: World) -> None:
    connection = await world.connect()
    days: list[str] = []

    def backfill_cursor(day: str) -> str:
      days.append(day)
      return "2025-12-31T23:00:00.000Z"

    sync = AsyncSpy({"fetched": 2})
    res = await world.call(routes.feed_backfill_route, spec(sync=sync, backfill_cursor=backfill_cursor), {"from": "2026-01-01"})
    assert res.status_code == 200
    assert days == ["2026-01-01"]
    assert (await world.row(connection))["last_order_synced_at"] == datetime(2025, 12, 31, 23, tzinfo=UTC)
    assert sync.last[1]["last_order_synced_at"] == "2025-12-31T23:00:00.000Z"
    assert body_of(res)["from"] == "2025-12-31T23:00:00.000Z"

  async def test_refuses_a_date_that_is_no_date(self, world: World) -> None:
    await world.connect()
    res = await world.call(routes.feed_backfill_route, spec(), {"from": "2026-02-31"})
    assert res.status_code == 400
    assert body_of(res)["error"] == "Ange ett giltigt startdatum (ÅÅÅÅ-MM-DD)."


class TestTransactionSync:
  async def test_requires_a_boolean(self, world: World) -> None:
    assert (await world.call(routes.feed_transaction_sync_route, spec(), {"enabled": "yes"})).status_code == 400

  async def test_answers_404_when_no_active_connection_was_updated(self, world: World) -> None:
    await world.connect(status="error")
    assert (await world.call(routes.feed_transaction_sync_route, spec(), {"enabled": True})).status_code == 404

  async def test_switches_the_nightly_sync(self, world: World) -> None:
    connection = await world.connect()
    res = await world.call(routes.feed_transaction_sync_route, spec(), {"enabled": True})
    assert body_of(res) == {"success": True, "enabled": True}
    assert (await world.row(connection))["transaction_sync_enabled"] is True


class TestDisconnect:
  async def test_revokes_locally_when_the_remote_revoke_raises_clears_the_credentials_and_emits(self, world: World) -> None:
    connection = await world.connect(shop_domain="shop.example", client_secret_encrypted="hemligt")
    revoke_remote = AsyncSpy(RuntimeError("gone"))
    s = spec()
    res = await world.call(routes.feed_disconnect_route, dataclasses.replace(s, disconnect=dataclasses.replace(s.disconnect, revoke_remote=revoke_remote)), {})
    assert res.status_code == 200
    assert len(revoke_remote.calls) == 1
    row = await world.row(connection)
    assert (row["status"], row["client_secret_encrypted"]) == ("revoked", None)
    assert row["disconnected_at"] is not None
    assert world.emit.wire() == [
      {
        "type": "shopify.disconnected",
        "payload": {
          "connectionId": connection,
          "shopDomain": "shop.example",
          "reason": "user",
          "userId": str(world.user.id),
          "companyId": str(world.company),
        },
      }
    ]

  async def test_an_event_that_fails_does_not_block_the_disconnect(self, world: World) -> None:
    connection = await world.connect()
    world.emit.error = RuntimeError("bus")
    assert (await world.call(routes.feed_disconnect_route, spec())).status_code == 200
    assert (await world.row(connection))["status"] == "revoked"

  async def test_answers_404_when_there_is_nothing_to_disconnect(self, world: World) -> None:
    await world.connect(status="revoked")
    assert (await world.call(routes.feed_disconnect_route, spec(), {})).status_code == 404


async def test_a_missing_capability_or_a_spent_rate_limit_answers_before_anything_runs(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  await world.connect()
  sync = AsyncSpy({"fetched": 2})
  limit = AsyncSpy(RateLimitResult(ok=False, response=JSONResponse({}, 429)))
  monkeypatch.setattr(routes, "check_rate_limit", limit)
  assert (await world.call(routes.feed_sync_route, spec(sync=sync))).status_code == 429
  assert limit.calls[0][1] == {"prefix": "shopify:sync", "identifier": str(world.user.id), "max_requests": 10, "window_ms": 60_000}
  monkeypatch.setattr(routes, "require_capability", AsyncSpy(JSONResponse({}, 403)))
  assert (await world.call(routes.feed_backfill_route, spec(sync=sync), {"from": "2026-01-01"})).status_code == 403
  assert len(limit.calls) == 1
  assert sync.calls == []


async def test_current_connections_keeps_one_attempt_per_store() -> None:
  rows = [
    {"id": "a1", "status": "error", "store": "a"},
    {"id": "b1", "status": "revoked", "store": "b"},
    {"id": "a2", "status": "active", "store": "a"},
    {"id": "b2", "status": "error", "store": "b"},
    {"id": "c1", "status": "pending", "store": "c"},
  ]
  assert [r["id"] for r in routes.current_connections(rows, lambda r: r["store"])] == ["a2", "c1"]
