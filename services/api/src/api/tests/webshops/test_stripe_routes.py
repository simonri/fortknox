"""Port of src/extensions/general/stripe/__tests__/connect-routes.test.ts (17).

The TS queued Supabase answers; here the connections and vouchers are real rows, read back after the call. Stripe, the sync, the
capability check, the rate limiter and the brand lookup's answer for a foreign host are the doubles."""

import dataclasses
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from api.auth.rate_limit_http import RateLimitResult
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.settings import settings
from api.stripe_payments import connect, extension, transaction_sync
from api.stripe_payments.transaction_sync import StripeTransactionSyncSummary
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.enable_banking_harness import RecordingEmit, RecordingLog, body_of, make_ctx, make_request
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import upsert_settings
from api.tests.ledger.owner_fakes import fake_if_stubbed, guard_sandbox
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.conftest import APP, BRAND_HOST, insert_brand, row
from api.tests.webshops.stripe_fakes import ACCOUNT, connect_account, install_stripe
from api.transactions import feed_connector_routes
from api.transactions.feed_connector_routes import MANUAL_SYNC_BUDGET_MS
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

pytestmark = pytest.mark.asyncio

CURSOR = datetime(2026, 9, 14, tzinfo=UTC)


class World:
  """The company, its connections, and one call of a registered Stripe route."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.log: RecordingLog
    self.emit: RecordingEmit
    ctx, self.log, self.emit = make_ctx(session, company, user.id)
    self.ctx = dataclasses.replace(ctx, extension_id="stripe")
    self.capability = AsyncSpy(None)
    self.limit = AsyncSpy(RateLimitResult(ok=True))
    self.sync = AsyncSpy(StripeTransactionSyncSummary())
    self.deauthorize = AsyncSpy(None)
    install_stripe(monkeypatch)
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP)
    for module in (extension, feed_connector_routes):
      monkeypatch.setattr(module, "require_capability", self.capability)
      monkeypatch.setattr(module, "check_rate_limit", self.limit)
    monkeypatch.setattr(connect, "deauthorize_account", self.deauthorize)
    monkeypatch.setattr(transaction_sync, "sync_stripe_balance_transactions", self.sync)
    fake_if_stubbed(monkeypatch, onboarding_service, "guard_sandbox", guard_sandbox)
    fake_if_stubbed(monkeypatch, onboarding_service, "sandbox_blocked_response", lambda: JSONResponse({"error": "sandlåda", "sandbox_blocked": True}, 403))

  async def connect(self, **columns: Any) -> UUID:
    return await connect_account(self.session, self.company, self.user.id, **columns)

  async def connections(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM stripe_connections WHERE company_id = :c ORDER BY created_at, id"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]

  async def call(self, method: str, path: str, body: Any = None, *, host: str = "test.local") -> Response:
    route = next((r for r in extension.stripe_extension.api_routes or [] if (r.method, r.path) == (method, path)), None)
    assert route is not None, f"{method} {path} must be registered"
    return await route.handler(make_request(method, path, body, raw=b"" if body is None else None, host=host), self.ctx)


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, company, user, monkeypatch)


async def test_the_registration() -> None:
  """What the dispatcher, the bus and core's payment-link bridge find."""
  ext = extension.stripe_extension
  assert (ext.id, ext.name, ext.version) == ("stripe", "Stripe-betalningar", "1.0.0")
  assert callable((ext.services or {})["createInvoicePaymentLink"])
  assert [h.event_type for h in ext.event_handlers or []] == ["invoice.paid", "credit_note.created"]


class TestConnect:
  async def test_blocks_anonymous_sandbox_users_before_any_external_call(self, world: World) -> None:
    world.ctx = dataclasses.replace(world.ctx, is_anonymous=True)
    response = await world.call("POST", "/connect", {})
    assert response.status_code == 403
    assert body_of(response)["sandbox_blocked"] is True
    assert await world.connections() == []

  async def test_blocks_sandbox_companies(self, world: World) -> None:
    await upsert_settings(world.session, world.company, world.user.id, is_sandbox=True)
    response = await world.call("POST", "/connect", {})
    assert response.status_code == 403
    assert body_of(response)["sandbox_blocked"] is True
    assert world.capability.calls == []

  async def test_returns_403_capability_blocked_when_not_entitled(self, world: World) -> None:
    world.capability.answer = JSONResponse({"capability_blocked": True, "capability": "stripe_payments"}, 403)
    response = await world.call("POST", "/connect", {})
    assert response.status_code == 403
    assert body_of(response)["capability_blocked"] is True
    assert world.capability.last[2] == "stripe_payments"

  async def test_answers_the_rate_limiter(self, world: World) -> None:
    world.limit.answer = RateLimitResult(ok=False, response=JSONResponse({"error": "slow down"}, 429))
    assert (await world.call("POST", "/connect", {})).status_code == 429
    assert world.limit.calls[-1][1] == {"prefix": "stripe:connect", "identifier": str(world.user.id), "max_requests": 10, "window_ms": 60_000}

  async def test_returns_503_when_connect_is_not_configured(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "STRIPE_CONNECT_CLIENT_ID", "")
    response = await world.call("POST", "/connect", {})
    assert response.status_code == 503
    assert body_of(response)["error"] == "Stripe-integrationen är inte konfigurerad på den här installationen."

  async def test_returns_409_when_an_active_connection_already_exists(self, world: World) -> None:
    await world.connect()
    response = await world.call("POST", "/connect", {})
    assert response.status_code == 409
    assert body_of(response)["error"] == "Företaget har redan ett anslutet Stripe-konto. Koppla från det först."

  async def test_returns_409_when_a_fresh_pending_connection_exists(self, world: World) -> None:
    # The double-click guard.
    await world.connect(status="pending", stripe_account_id=None, oauth_state=uuid4(), created_at=datetime.now(UTC) - timedelta(seconds=50))
    response = await world.call("POST", "/connect", {})
    assert response.status_code == 409
    assert body_of(response)["error"] == "En anslutning pågår redan. Vänta och försök igen."
    assert len(await world.connections()) == 1

  async def test_supersedes_a_stale_pending_attempt(self, world: World) -> None:
    stale = await world.connect(status="pending", stripe_account_id=None, oauth_state=uuid4(), created_at=datetime.now(UTC) - timedelta(seconds=70))
    assert (await world.call("POST", "/connect", {})).status_code == 200
    superseded = await row(world.session, "stripe_connections", stale)
    assert (superseded["status"], superseded["error_message"], superseded["oauth_state"]) == ("error", "Superseded by new connection attempt", None)
    assert [c["status"] for c in await world.connections()] == ["error", "pending"]

  async def test_stages_a_pending_connection_and_returns_the_stripe_authorize_url(self, world: World) -> None:
    response = await world.call("POST", "/connect", {})
    assert response.status_code == 200
    url = urlsplit(body_of(response)["url"])
    query = {key: values[0] for key, values in parse_qs(url.query).items()}
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://connect.stripe.com/oauth/authorize"
    [staged] = await world.connections()
    # The callback locates the row by its state alone.
    assert query == {
      "response_type": "code",
      "client_id": "ca_test_123",
      "scope": "read_write",
      "state": str(staged["oauth_state"]),
      "redirect_uri": f"{APP}/extensions/stripe/callback",
    }
    assert (staged["status"], staged["livemode"], staged["user_id"], staged["stripe_account_id"]) == ("pending", False, world.user.id, None)

  async def test_records_the_brand_origin_keeping_the_redirect_uri_canonical(self, world: World) -> None:
    await insert_brand(world.session, world.user)
    response = await world.call("POST", "/connect", {}, host=BRAND_HOST)
    assert response.status_code == 200
    [staged] = await world.connections()
    assert (staged["status"], staged["return_origin"]) == ("pending", f"https://{BRAND_HOST}")
    # Stripe only accepts the registered callback, so the provider leg stays canonical.
    assert parse_qs(urlsplit(body_of(response)["url"]).query)["redirect_uri"] == [f"{APP}/extensions/stripe/callback"]

  async def test_records_the_canonical_origin_for_a_host_that_is_not_a_registered_brand(self, world: World) -> None:
    await world.call("POST", "/connect", {}, host="evil.example")
    [staged] = await world.connections()
    assert staged["return_origin"] == APP

  async def test_answers_500_when_the_pending_row_cannot_be_written(self, world: World) -> None:
    # A user id no users row holds: the foreign key refuses the insert.
    world.ctx = dataclasses.replace(world.ctx, user_id=str(uuid4()))
    response = await world.call("POST", "/connect", {})
    assert response.status_code == 500
    assert body_of(response)["error"] == "Kunde inte starta anslutningen. Försök igen."
    [(message, fields)] = world.log.calls["error"]
    assert (message, fields["code"], fields["companyId"]) == ("[stripe] Failed to stage pending connection", "23503", str(world.company))


class TestDisconnect:
  async def test_returns_404_when_no_connection_exists(self, world: World) -> None:
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 404

  async def test_deauthorizes_an_active_connection_and_marks_it_revoked(self, world: World) -> None:
    connection = await world.connect(oauth_state=uuid4())
    assert (await world.call("DELETE", "/disconnect", {"connection_id": str(connection)})).status_code == 200
    assert world.deauthorize.last == (ACCOUNT,)
    stored = await row(world.session, "stripe_connections", connection)
    assert (stored["status"], stored["oauth_state"]) == ("revoked", None)
    [emitted] = world.emit.wire()
    assert emitted["type"] == "stripe.disconnected"
    assert (emitted["payload"]["stripeAccountId"], emitted["payload"]["reason"]) == (ACCOUNT, "user")

  async def test_never_deauthorizes_a_connection_that_is_not_active(self, world: World) -> None:
    connection = await world.connect(status="error")
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 200
    assert world.deauthorize.calls == []
    assert (await row(world.session, "stripe_connections", connection))["status"] == "revoked"

  async def test_still_revokes_locally_when_stripe_deauthorize_fails(self, world: World) -> None:
    connection = await world.connect()
    world.deauthorize.answer = Exception("already revoked")
    assert (await world.call("DELETE", "/disconnect", {})).status_code == 200
    assert (await row(world.session, "stripe_connections", connection))["status"] == "revoked"


class TestStatus:
  async def test_prefers_the_active_connection_and_reports_configured(self, world: World) -> None:
    active = await world.connect(livemode=True, created_at=datetime(2026, 9, 1, tzinfo=UTC))
    await world.connect(status="error", stripe_account_id=None, created_at=datetime(2026, 9, 2, tzinfo=UTC))
    response = await world.call("GET", "/status")
    assert response.status_code == 200
    body = body_of(response)
    assert body["configured"] is True
    assert body["connection"]["id"] == str(active)
    assert list(body["connection"]) == [
      "id",
      "status",
      "stripe_account_id",
      "livemode",
      "display_name",
      "error_message",
      "connected_at",
      "last_event_created_at",
      "transaction_sync_enabled",
      "last_balance_txn_synced_at",
    ]


class TestSync:
  async def test_answers_the_summary_with_its_flags_only_when_set(self, world: World) -> None:
    await world.connect()
    world.sync.answer = StripeTransactionSyncSummary(fetched=5, imported=2, foreign_currency=3)
    counts = {"fetched": 5, "imported": 2, "duplicates": 0, "errors": 0, "foreignCurrency": 3}
    assert body_of(await world.call("POST", "/sync"))["transactions"] == counts
    world.sync.answer = StripeTransactionSyncSummary(fetched=5, imported=2, foreign_currency=3, deadline_reached=True, revoked=True)
    assert body_of(await world.call("POST", "/sync"))["transactions"] == {**counts, "deadlineReached": True, "revoked": True}


class TestBackfill:
  async def test_rejects_a_date_it_cannot_honour_with_400(self, world: World) -> None:
    await world.connect()
    for start in (None, "igar", "2026-02-31", "3000-01-01", "1990-01-01"):
      response = await world.call("POST", "/backfill", {} if start is None else {"from": start})
      assert response.status_code == 400, f"from={start}"
    assert world.sync.calls == []

  async def test_returns_404_without_an_active_connection(self, world: World) -> None:
    await world.connect(company_id=await make_company(world.session, world.user, name="Annan AB"))
    response = await world.call("POST", "/backfill", {"from": "2026-01-01"})
    assert response.status_code == 404
    assert body_of(response)["error"] == "Inget anslutet Stripe-konto."
    assert world.sync.calls == []

  async def test_moves_the_cursor_to_swedish_midnight_of_the_chosen_date_and_syncs_from_there(self, world: World) -> None:
    # Rows are dated on the Swedish day (crm#1344): 1 January starts at 23:00Z on 31 December, or its first hour would fall
    # outside the backfill.
    connection = await world.connect(last_balance_txn_synced_at=CURSOR, error_message="Fel")
    world.sync.answer = StripeTransactionSyncSummary(fetched=6, imported=9)
    before = time.time() * 1000
    response = await world.call("POST", "/backfill", {"from": "2026-01-01"})
    assert response.status_code == 200
    body = body_of(response)
    assert body["from"] == "2025-12-31T23:00:00.000Z"
    assert body["transactions"]["imported"] == 9
    stored = await row(world.session, "stripe_connections", connection)
    # The backfill clears the last sync error like every other feed's does.
    assert (stored["last_balance_txn_synced_at"], stored["error_message"]) == (datetime(2025, 12, 31, 23, tzinfo=UTC), None)
    # The sync must see the moved cursor, not the stored one, under the shops' manual budget (accounted#209).
    _, synced, log, deadline_ms = world.sync.last
    assert synced["last_balance_txn_synced_at"] == "2025-12-31T23:00:00.000Z"
    assert log is None
    assert before < deadline_ms <= time.time() * 1000 + MANUAL_SYNC_BUDGET_MS

  async def test_starts_after_a_hand_entered_samlingsverifikat_on_1686_at_swedish_midnight(self, world: World) -> None:
    # crm#1386: the company booked 1-17 October by hand in one voucher dated the 17th, then fetched from the 17th to catch a
    # payment made at 01:00 on the 18th. The 17th's rows are in that voucher already: the fetch starts on the 18th.
    connection = await world.connect(last_balance_txn_synced_at=CURSOR)
    period = await insert_fiscal_period(world.session, world.user.id, world.company)
    await insert_posted_journal_entry(
      world.session,
      Seeded(user_id=world.user.id, company_id=world.company, fiscal_period_id=period),
      voucher_number=1,
      entry_date=date(2026, 10, 17),
      lines=(Line("1686", debit_amount=1000), Line("3001", credit_amount=1000)),
    )
    world.sync.answer = StripeTransactionSyncSummary(fetched=1, imported=2)
    response = await world.call("POST", "/backfill", {"from": "2026-10-17"})
    assert response.status_code == 200
    body = body_of(response)
    assert (body["booked_through"], body["from"]) == ("2026-10-17", "2026-10-17T22:00:00.000Z")
    stored = await row(world.session, "stripe_connections", connection)
    assert stored["last_balance_txn_synced_at"] == datetime(2026, 10, 17, 22, tzinfo=UTC)
