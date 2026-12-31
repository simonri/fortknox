"""Ports of src/app/api/extensions/stripe/callback/__tests__/route.test.ts (16), zettle/callback/__tests__/route.test.ts (8)
and zettle/callback/__tests__/brand-login.test.ts (2), through the routes.

The TS queued the pending row, the replay insert and the activation; here they are rows. The partner is faked at its own
door: billing's Stripe client, and Zettle's OAuth host behind fetch_with_timeout. `/api` is not in Fortknox's paths, so the
login's `next` is the web app's page of the same path."""

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth.oauth_codes import hash_auth_code
from api.billing import service as billing
from api.events.bus import event_bus
from api.models.user import User
from api.settings import settings
from api.stripe_payments import connect as stripe_connect
from api.tests.fixtures.pg import insert_company, scalar
from api.tests.ledger.conftest import anonymous
from api.tests.webshops.conftest import APP, BRAND_HOST, enable, insert, insert_brand, row
from api.zettle import oauth as zettle_oauth
from api.zettle.credentials import refresh_token_of
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BRAND = f"https://{BRAND_HOST}"


class Partner:
  """What the partner was asked, and an act that lands while it answers."""

  def __init__(self) -> None:
    self.codes: list[str] = []
    self.meanwhile: Any = None


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  events: list[Any] = []

  async def emit(event: Any, *, session: AsyncSession | None = None) -> None:
    events.append(event)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


async def code_burned(session: AsyncSession, code: str) -> bool:
  return bool(await scalar(session, "SELECT count(*) FROM oauth_used_codes WHERE code_hash = :h", h=hash_auth_code(code)))


def location(response: httpx.Response) -> str:
  assert response.status_code == 307
  return response.headers["location"]


async def supersede(session: AsyncSession, table: str, row_id: UUID) -> None:
  await session.execute(text(f"UPDATE {table} SET status = 'error', oauth_state = NULL WHERE id = :id"), {"id": row_id})


class TestStripeCallback:
  URL = "/extensions/stripe/callback"
  HOME = f"{APP}/import?mode=stripe"

  @pytest.fixture(autouse=True)
  def stripe(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, emitted: list[Any]) -> Partner:
    partner = Partner()

    def token(params: dict[str, str]) -> Any:
      assert params["grant_type"] == "authorization_code"
      partner.codes.append(params["code"])
      return SimpleNamespace(stripe_user_id="acct_123", livemode=False)

    def retrieve(account_id: str) -> Any:
      assert account_id == "acct_123"
      return SimpleNamespace(business_profile=None, settings=SimpleNamespace(dashboard=SimpleNamespace(display_name="Test Shop")), email="x@example.se")

    client = SimpleNamespace(oauth=SimpleNamespace(token=token), v1=SimpleNamespace(accounts=SimpleNamespace(retrieve=retrieve)))
    monkeypatch.setattr(billing, "get_stripe", lambda: client)
    real = stripe_connect.fetch_account_display_name

    async def display_name(account_id: str) -> str | None:
      if partner.meanwhile is not None:
        await partner.meanwhile()
      return await real(account_id)

    monkeypatch.setattr(stripe_connect, "fetch_account_display_name", display_name)
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP)
    enable(monkeypatch, "stripe")
    return partner

  async def pending(self, session: AsyncSession, company: UUID, user_id: UUID, **columns: Any) -> tuple[UUID, dict[str, str]]:
    state = uuid4()
    row_id = await insert(session, "stripe_connections", company_id=company, user_id=user_id, status="pending", oauth_state=state, **columns)
    return row_id, {"code": "ac_123", "state": str(state)}

  async def untouched(self, session: AsyncSession, row_id: UUID, partner: Partner) -> None:
    assert (await row(session, "stripe_connections", row_id))["status"] == "pending"
    assert (await row(session, "stripe_connections", row_id))["oauth_state"] is not None
    assert not await code_burned(session, "ac_123")
    assert partner.codes == []

  async def test_activates_the_connection_and_turns_the_feed_on_by_default(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, emitted: list[Any]
  ) -> None:
    row_id, params = await self.pending(session, company, user.id)
    response = await client.get(self.URL, params=params)
    assert location(response) == f"{self.HOME}&stripe_connected=true"
    stored = await row(session, "stripe_connections", row_id)
    # Feed-only product: a completed OAuth must leave the nightly sync armed.
    assert (stored["status"], stored["stripe_account_id"], stored["livemode"], stored["display_name"]) == ("active", "acct_123", False, "Test Shop")
    assert (stored["oauth_state"], stored["transaction_sync_enabled"]) == (None, True)
    # The balance-transaction cursor starts at the connection moment (issue #2631).
    assert isinstance(stored["connected_at"], datetime)
    assert stored["last_balance_txn_synced_at"] == stored["connected_at"]
    [event] = emitted
    assert (event.type, event.payload.connection_id, event.payload.stripe_account_id) == ("stripe.connected", str(row_id), "acct_123")

  async def test_refuses_activation_when_connect_superseded_the_row_mid_callback(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stripe: Partner, emitted: list[Any]
  ) -> None:
    row_id, params = await self.pending(session, company, user.id)

    async def superseded() -> None:
      await supersede(session, "stripe_connections", row_id)

    stripe.meanwhile = superseded
    assert location(await client.get(self.URL, params=params)) == f"{self.HOME}&stripe_error=invalid_state"
    assert emitted == []
    assert (await row(session, "stripe_connections", row_id))["stripe_account_id"] is None

  async def test_503_when_the_extension_is_not_enabled(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stripe: Partner, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    row_id, params = await self.pending(session, company, user.id)
    enable(monkeypatch)
    assert (await client.get(self.URL, params=params)).status_code == 503
    await self.untouched(session, row_id, stripe)

  async def test_an_unknown_state_never_activates(self, client: httpx.AsyncClient, stripe: Partner) -> None:
    assert location(await client.get(self.URL, params={"code": "ac_123", "state": "unknown-state"})) == f"{self.HOME}&stripe_error=invalid_state"
    assert stripe.codes == []

  async def test_an_authorization_code_works_once(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stripe: Partner) -> None:
    _, params = await self.pending(session, company, user.id)
    await session.execute(text("INSERT INTO oauth_used_codes (code_hash) VALUES (:h)"), {"h": hash_auth_code("ac_123")})
    assert location(await client.get(self.URL, params=params)) == f"{self.HOME}&stripe_error=invalid_state"
    assert stripe.codes == []

  async def test_reports_the_conflict_when_the_account_is_already_connected(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await insert_company(session, user.id, name="Andra AB")
    await insert(session, "stripe_connections", company_id=other, user_id=user.id, status="active", stripe_account_id="acct_123")
    row_id, params = await self.pending(session, company, user.id)
    assert location(await client.get(self.URL, params=params)) == f"{self.HOME}&stripe_error=account_already_connected"
    stored = await row(session, "stripe_connections", row_id)
    assert (stored["status"], stored["error_message"]) == ("error", "Stripe-kontot är redan anslutet till ett företag.")

  async def test_missing_parameters_never_reach_stripe(self, client: httpx.AsyncClient, stripe: Partner) -> None:
    assert location(await client.get(self.URL, params={"state": str(uuid4())})) == f"{self.HOME}&stripe_error=missing_parameters"
    assert stripe.codes == []

  async def test_a_different_user_is_refused_without_burning_the_code_or_marking_the_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, other_user: User, stripe: Partner
  ) -> None:
    row_id, params = await self.pending(session, company, other_user.id)
    url = unquote(location(await client.get(self.URL, params=params)))
    assert url.startswith(f"{self.HOME}&stripe_error=")
    assert "annat användarkonto" in url
    assert "stripe_connected" not in url
    await self.untouched(session, row_id, stripe)

  async def test_an_anonymous_browser_goes_to_login_with_the_callback_preserved(
    self, app: FastAPI, session: AsyncSession, company: UUID, user: User, stripe: Partner
  ) -> None:
    row_id, params = await self.pending(session, company, user.id)
    url = urlsplit(location(await anonymous(app, "GET", self.URL, params=params)))
    assert (f"{url.scheme}://{url.netloc}", url.path) == (APP, "/login")
    assert parse_qs(url.query)["next"] == [f"{self.URL}?code=ac_123&state={params['state']}"]
    await self.untouched(session, row_id, stripe)

  async def test_an_unknown_state_has_no_session_to_consult(self, app: FastAPI) -> None:
    # Nothing to bind to: a signed-out browser gets the error, not the login.
    response = await anonymous(app, "GET", self.URL, params={"code": "ac_123", "state": "unknown-state"})
    assert location(response) == f"{self.HOME}&stripe_error=invalid_state"

  async def test_a_signed_out_callback_goes_to_the_login_on_the_brand_host(
    self, app: FastAPI, session: AsyncSession, company: UUID, user: User, stripe: Partner
  ) -> None:
    # Also "reads the recorded origin with the pending row": the bounce goes where return_origin says.
    await insert_brand(session, user)
    row_id, params = await self.pending(session, company, user.id, return_origin=BRAND)
    url = urlsplit(location(await anonymous(app, "GET", self.URL, params=params)))
    assert (f"{url.scheme}://{url.netloc}", url.path) == (BRAND, "/login")
    assert parse_qs(url.query)["next"] == [f"{self.URL}?code=ac_123&state={params['state']}"]
    await self.untouched(session, row_id, stripe)

  async def test_a_completed_connection_returns_to_the_brand_host(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_brand(session, user)
    _, params = await self.pending(session, company, user.id, return_origin=BRAND)
    assert location(await client.get(self.URL, params=params)) == f"{BRAND}/import?mode=stripe&stripe_connected=true"

  async def test_a_denial_returns_to_the_brand_host(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_brand(session, user)
    _, params = await self.pending(session, company, user.id, return_origin=BRAND)
    denied = {"error": "access_denied", "error_description": "nej", "state": params["state"]}
    assert location(await client.get(self.URL, params=denied)) == f"{BRAND}/import?mode=stripe&stripe_error=nej"

  async def test_an_origin_that_is_no_brand_keeps_the_canonical_login(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    _, params = await self.pending(session, company, user.id, return_origin="https://evil.example")
    assert location(await anonymous(app, "GET", self.URL, params=params)).startswith(f"{APP}/login?")

  async def test_never_sends_a_completed_connection_to_a_tampered_return_origin(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    _, params = await self.pending(session, company, user.id, return_origin="https://evil.example")
    assert location(await client.get(self.URL, params=params)) == f"{self.HOME}&stripe_connected=true"

  async def test_the_web_apps_hop_reads_the_redirect_as_json(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    _, params = await self.pending(session, company, user.id)
    response = await client.get(self.URL, params=params, headers={"Accept": "application/json"})
    assert (response.status_code, response.json()) == (200, {"redirect": f"{self.HOME}&stripe_connected=true"})
    assert response.headers["cache-control"] == "no-store"


class TestZettleCallback:
  URL = "/extensions/zettle/callback"
  HOME = f"{APP}/import?mode=zettle"

  @pytest.fixture(autouse=True)
  def zettle(self, monkeypatch: pytest.MonkeyPatch, emitted: list[Any]) -> Partner:
    partner = Partner()

    async def fetch(url: str, init: Any, _options: Any) -> httpx.Response:
      if url == "https://oauth.zettle.com/token":
        form = parse_qs(init["body"])
        assert (form["grant_type"], form["client_secret"]) == (["authorization_code"], ["hemlig"])
        assert form["redirect_uri"] == [f"{APP}{self.URL}"]
        assert init["redirect"] == "error"
        partner.codes.append(form["code"][0])
        return httpx.Response(200, text=json.dumps({"access_token": "access", "refresh_token": "refresh", "expires_in": 7200}))
      assert url == "https://oauth.zettle.com/users/self"
      assert init["headers"]["Authorization"] == "Bearer access"
      if partner.meanwhile is not None:
        await partner.meanwhile()
      return httpx.Response(200, text=json.dumps({"uuid": "u", "organizationUuid": "org-uuid-1"}))

    monkeypatch.setattr(zettle_oauth, "fetch_with_timeout", fetch)
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", APP)
    monkeypatch.setattr(settings, "ZETTLE_CLIENT_ID", "klient")
    monkeypatch.setattr(settings, "ZETTLE_CLIENT_SECRET", "hemlig")
    monkeypatch.setattr(settings, "ZETTLE_CREDENTIALS_ENCRYPTION_KEY", "nyckel")
    enable(monkeypatch, "zettle")
    return partner

  async def pending(self, session: AsyncSession, company: UUID, user_id: UUID, **columns: Any) -> tuple[UUID, dict[str, str]]:
    state = str(uuid4())
    row_id = await insert(session, "zettle_connections", company_id=company, user_id=user_id, status="pending", oauth_state=state, **columns)
    return row_id, {"code": "ac_123", "state": state}

  async def test_activates_the_pending_row_that_carries_the_state(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, emitted: list[Any]
  ) -> None:
    row_id, params = await self.pending(session, company, user.id)
    assert location(await client.get(self.URL, params=params)) == f"{self.HOME}&zettle_connected=true"
    stored = await row(session, "zettle_connections", row_id)
    assert (stored["status"], stored["organization_uuid"], stored["oauth_state"]) == ("active", "org-uuid-1", None)
    # The refresh token is stored sealed.
    assert stored["refresh_token_encrypted"] != "refresh"
    assert refresh_token_of(stored) == "refresh"
    [event] = emitted
    assert (event.type, event.payload.organization_uuid) == ("zettle.connected", "org-uuid-1")

  async def test_seeds_the_purchase_cursor_with_the_connection_moment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Without this the first sync would backfill history already booked from the bank side (issue #2570).
    row_id, params = await self.pending(session, company, user.id)
    await client.get(self.URL, params=params)
    stored = await row(session, "zettle_connections", row_id)
    assert isinstance(stored["last_order_synced_at"], datetime)
    assert stored["last_order_synced_at"] == stored["connected_at"]
    assert stored["transaction_sync_enabled"] is True

  async def test_refuses_activation_when_connect_invalidated_the_row_mid_callback(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, zettle: Partner
  ) -> None:
    row_id, params = await self.pending(session, company, user.id)

    async def superseded() -> None:
      await supersede(session, "zettle_connections", row_id)

    zettle.meanwhile = superseded
    assert location(await client.get(self.URL, params=params)) == f"{self.HOME}&zettle_error=invalid_state"
    stored = await row(session, "zettle_connections", row_id)
    # Must not fall through into the conflict/error cleanup either.
    assert (stored["status"], stored["error_message"], stored["refresh_token_encrypted"]) == ("error", None, None)

  async def test_returns_to_the_brand_origin_the_flow_started_on(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_brand(session, user)
    _, params = await self.pending(session, company, user.id, return_origin=BRAND)
    assert location(await client.get(self.URL, params=params)) == f"{BRAND}/import?mode=zettle&zettle_connected=true"

  async def test_never_redirects_to_a_tampered_return_origin(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_brand(session, user)
    for tampered in ("https://evil.example", f"{BRAND}:8443", f"http://{BRAND_HOST}", "inte en adress"):
      _, params = await self.pending(session, company, user.id, return_origin=tampered)
      denied = {"error": "access_denied", "state": params["state"]}
      assert location(await client.get(self.URL, params=denied)) == f"{self.HOME}&zettle_error=access_denied"
    _, params = await self.pending(session, company, user.id, return_origin="https://evil.example")
    assert location(await client.get(self.URL, params=params)) == f"{self.HOME}&zettle_connected=true"

  async def test_returns_a_denial_to_the_stored_brand_origin(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, zettle: Partner
  ) -> None:
    await insert_brand(session, user)
    _, params = await self.pending(session, company, user.id, return_origin=BRAND)
    response = await client.get(self.URL, params={"error": "access_denied", "state": params["state"]})
    assert location(response) == f"{BRAND}/import?mode=zettle&zettle_error=access_denied"
    assert zettle.codes == []

  async def test_503_when_the_extension_is_not_enabled(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    row_id, params = await self.pending(session, company, user.id)
    enable(monkeypatch)
    assert (await client.get(self.URL, params=params)).status_code == 503
    assert (await row(session, "zettle_connections", row_id))["status"] == "pending"

  async def test_an_unknown_state_is_invalid(self, client: httpx.AsyncClient, zettle: Partner) -> None:
    assert location(await client.get(self.URL, params={"code": "ac_123", "state": "unknown-state"})) == f"{self.HOME}&zettle_error=invalid_state"
    assert zettle.codes == []

  async def test_a_signed_out_merchant_goes_to_the_login_on_the_brand_host(
    self, app: FastAPI, session: AsyncSession, company: UUID, user: User, zettle: Partner
  ) -> None:
    await insert_brand(session, user)
    row_id, params = await self.pending(session, company, user.id, return_origin=BRAND)
    url = urlsplit(location(await anonymous(app, "GET", self.URL, params=params)))
    assert (f"{url.scheme}://{url.netloc}", url.path) == (BRAND, "/login")
    assert parse_qs(url.query)["next"] == [f"{self.URL}?code=ac_123&state={params['state']}"]
    assert (await row(session, "zettle_connections", row_id))["status"] == "pending"
    assert not await code_burned(session, "ac_123")
    assert zettle.codes == []

  async def test_a_flow_with_no_recorded_origin_keeps_the_canonical_login(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    _, params = await self.pending(session, company, user.id)
    assert location(await anonymous(app, "GET", self.URL, params=params)).startswith(f"{APP}/login?")
