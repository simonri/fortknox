"""Ports of src/extensions/general/woocommerce/__tests__/verify-store.test.ts (16) and connect.test.ts (11). The TS queued
Supabase answers; here the pending rows are real, read back after the call."""

import dataclasses
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.auth import rate_limit_http
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE
from api.common.route_context import request_user
from api.integrations.registry import extension_registry
from api.models.user import User
from api.settings import settings
from api.tests.banking.enable_banking_harness import body_of, make_request
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.woocommerce_world import KEY, STORE, World
from api.woocommerce import connect, extension
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

PATH = "/verify-store"
SUFFIX = "1a2b3c4"
RESTART = "Tecknen stämmer inte med nyckeln. Starta om anslutningen och ta bort den oanvända API-nyckeln i butikens WooCommerce-inställningar."


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  monkeypatch.setattr(rate_limit_http, "is_rate_limiter_configured", lambda: True)
  signed_in = World(session, company, user, monkeypatch)
  await signed_in.sign_in()
  return signed_in


@pytest.fixture
def one_try(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  """No shared rate limiter bounds the tries."""
  monkeypatch.setattr(rate_limit_http, "is_rate_limiter_configured", lambda: False)


@pytest.fixture
def registered() -> Iterator[None]:
  """woocommerce in the extension registry for the case that goes through the /extensions/ext dispatcher: the core-only run
  (FORTKNOX_INTEGRATIONS_ENABLED empty) does not load it."""
  if extension_registry.get("woocommerce") is not None:
    yield
    return
  extension_registry.register(extension.woocommerce_extension)
  try:
    yield
  finally:
    extension_registry.unregister("woocommerce")


async def verify(world: World, connection_id: object, key_suffix: str = SUFFIX) -> Response:
  return await world.call("POST", PATH, {"connection_id": str(connection_id), "key_suffix": key_suffix})


async def assert_parked(world: World, connection_id: UUID, message: str) -> None:
  stored = await world.stored(connection_id)
  assert (stored["status"], stored["error_message"]) == ("error", message)
  assert [stored[column] for column in connect.WIPED_COLUMNS] == [None] * len(connect.WIPED_COLUMNS)


def before_the_flip(monkeypatch: pytest.MonkeyPatch, step: Callable[[], Awaitable[None]]) -> None:
  """Something happens between the recorded proof and the activation."""
  activate = connect.activate_if_complete

  async def interrupted(session: AsyncSession, connection_id: Any, now: datetime | None = None) -> connect.ActivationResult:
    await step()
    return await activate(session, connection_id, now)

  monkeypatch.setattr(connect, "activate_if_complete", interrupted)


@pytest.mark.asyncio
class TestVerifyStore:
  @pytest.mark.usefixtures("registered")
  async def test_answers_401_without_a_session(self, world: World, app: FastAPI) -> None:
    connection = await world.staged()
    before = await world.stored(connection)
    override = app.dependency_overrides.pop(request_user)
    try:
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
        response = await anonymous.post("/extensions/ext/woocommerce/verify-store", json={"connection_id": str(connection), "key_suffix": SUFFIX})
    finally:
      app.dependency_overrides[request_user] = override
    assert response.status_code == 401
    assert await world.stored(connection) == before

  async def test_blocks_a_sandbox_session_before_reading_anything(self, world: World) -> None:
    connection = await world.staged()
    world.ctx = dataclasses.replace(world.ctx, is_anonymous=True)
    assert (await verify(world, connection)).status_code == 403
    assert (await world.stored(connection))["status"] == "pending"

  @pytest.mark.parametrize(
    "raw",
    [
      "{}",
      "null",
      '{"connection_id": "%s", "key_suffix": "1a2b3c"}',
      '{"connection_id": "%s", "key_suffix": "' + KEY + '"}',
      '{"connection_id": "conn-1", "key_suffix": "1a2b3c4"}',
    ],
    ids=["no body", "a JSON null body", "a short suffix", "a whole key", "a connection id that is not a uuid"],
  )
  async def test_answers_400_and_never_reads_a_connection(self, world: World, raw: str) -> None:
    connection = await world.staged()
    request = make_request("POST", PATH, raw=raw.replace("%s", str(connection)).encode())
    response = await world.call("POST", PATH, request=request)
    assert response.status_code == 400
    assert body_of(response) == {
      "error": "Ange de sista 7 tecknen i konsumentnyckeln.",
      "error_en": "Enter the last 7 characters of the consumer key.",
    }
    assert (await world.stored(connection))["browser_confirmed_at"] is None

  async def test_answers_404_when_no_pending_connection_of_the_company_has_that_id(self, world: World) -> None:
    foreign = await world.staged(company_id=await make_company(world.session, world.user, name="Annan AB"))
    closed = await world.attempt("error")
    for connection_id in (uuid4(), foreign, closed):
      assert (await verify(world, connection_id)).status_code == 404
    assert (await world.stored(foreign))["status"] == "pending"

  async def test_refuses_a_colleague(self, world: World) -> None:
    connection = await world.staged(user_id=await insert_user(world.session))
    response = await verify(world, connection)
    assert (response.status_code, body_of(response)["error"]) == (403, FLOW_INITIATOR_MISMATCH_MESSAGE)
    stored = await world.stored(connection)
    assert (stored["status"], stored["browser_confirmed_at"]) == ("pending", None)

  @pytest.mark.parametrize("keys", [{}, {"consumer_key_encrypted": None, "consumer_secret_encrypted": None}], ids=["staged", "no key yet"])
  async def test_parks_a_handshake_past_its_ttl(self, world: World, keys: dict[str, Any]) -> None:
    connection = await world.staged(created_at=datetime.now(UTC) - timedelta(minutes=16), **keys)
    response = await verify(world, connection)
    assert (response.status_code, body_of(response)["code"]) == (409, "expired")
    await assert_parked(world, connection, connect.HANDSHAKE_EXPIRED_MESSAGE)

  async def test_answers_409_while_the_store_has_not_sent_a_key(self, world: World) -> None:
    connection = await world.staged(consumer_key_encrypted=None, consumer_secret_encrypted=None)
    before = await world.stored(connection)
    response = await verify(world, connection)
    assert (response.status_code, body_of(response)["code"]) == (409, "not_approved")
    assert await world.stored(connection) == before

  async def test_a_wrong_suffix_confirms_and_activates_nothing_and_the_rate_limiter_bounds_the_tries(self, world: World) -> None:
    connection = await world.staged()
    before = await world.stored(connection)
    response = await verify(world, connection, "fffffff")
    assert (response.status_code, body_of(response)["code"]) == (400, "suffix_mismatch")
    assert "försök igen" in body_of(response)["error"]
    assert await world.stored(connection) == before
    assert world.emit.wire() == []
    limit = world.rate_limit.calls[-1][1]
    assert (limit["prefix"], limit["identifier"], limit["max_requests"], limit["window_ms"]) == (
      "woocommerce:verify-store",
      str(world.user.id),
      10,
      15 * 60_000,
    )

  @pytest.mark.usefixtures("one_try")
  async def test_one_try_a_wrong_suffix_ends_the_attempt(self, world: World) -> None:
    connection = await world.staged()
    response = await verify(world, connection, "fffffff")
    assert (response.status_code, body_of(response)["code"], body_of(response)["error"]) == (400, "suffix_mismatch", RESTART)
    await assert_parked(world, connection, RESTART)
    assert world.emit.wire() == []

  @pytest.mark.usefixtures("one_try")
  async def test_one_try_refuses_a_try_that_finds_the_state_already_claimed(self, world: World) -> None:
    connection = await world.staged(oauth_state=None)
    # The right suffix: it must not matter once the try is used.
    response = await verify(world, connection)
    assert (response.status_code, body_of(response)["code"]) == (409, "try_used")
    stored = await world.stored(connection)
    assert (stored["status"], stored["browser_confirmed_at"]) == ("pending", None)
    assert world.emit.wire() == []

  @pytest.mark.usefixtures("one_try")
  async def test_one_try_claims_the_state_before_comparing(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    connection = await world.staged()

    def crash(*_args: object) -> bool:
      raise RuntimeError("comparing")

    monkeypatch.setattr(connect, "key_suffix_matches", crash)
    with pytest.raises(RuntimeError, match="comparing"):
      await verify(world, connection)
    assert (await world.stored(connection))["oauth_state"] is None

  @pytest.mark.usefixtures("one_try")
  async def test_one_try_takes_the_store_live_when_it_matches(self, world: World) -> None:
    connection = await world.staged()
    assert (await verify(world, connection)).status_code == 200
    assert (await world.stored(connection))["status"] == "active"
    assert len(world.emit.wire()) == 1

  async def test_takes_the_store_live_when_the_suffix_matches_as_the_admin_shows_it(self, world: World) -> None:
    connection = await world.staged()
    response = await verify(world, connection, "***1A2B3C4")
    assert (response.status_code, body_of(response)) == (200, {"success": True, "connection_id": str(connection)})
    stored = await world.stored(connection)
    assert (stored["status"], stored["transaction_sync_enabled"], stored["oauth_state"]) == ("active", True, None)
    assert stored["browser_confirmed_at"] is not None
    payload = {"connectionId": str(connection), "storeUrl": STORE, "userId": str(world.user.id), "companyId": str(world.company)}
    assert world.emit.wire() == [{"type": "woocommerce.connected", "payload": payload}]

  async def test_a_failed_event_does_not_take_the_connection_back(self, world: World) -> None:
    connection = await world.staged()
    world.emit.error = Exception("bus down")
    assert (await verify(world, connection)).status_code == 200
    assert (await world.stored(connection))["status"] == "active"

  async def test_parks_the_attempt_when_the_store_is_already_connected_to_a_company(self, world: World) -> None:
    await world.connect(company_id=await make_company(world.session, world.user, name="Annan AB"))
    connection = await world.staged()
    response = await verify(world, connection)
    assert (response.status_code, body_of(response)["code"]) == (409, "conflict")
    await assert_parked(world, connection, "Butiken är redan ansluten till ett företag.")
    assert world.emit.wire() == []

  async def test_parks_the_attempt_when_the_window_closes_between_the_check_and_the_flip(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # 14 minutes old when read; the flip lands two minutes later, past the TTL.
    connection = await world.staged(created_at=datetime.now(UTC) - timedelta(minutes=14))
    later = timedelta(0)

    class Clock(datetime):
      @classmethod
      def now(cls, tz: Any = None) -> datetime:
        return datetime.now(tz) + later

    async def two_minutes_pass() -> None:
      nonlocal later
      later = timedelta(minutes=2)

    monkeypatch.setattr(connect, "datetime", Clock)
    before_the_flip(monkeypatch, two_minutes_pass)
    response = await verify(world, connection)
    assert (response.status_code, body_of(response)["code"]) == (409, "expired")
    await assert_parked(world, connection, connect.HANDSHAKE_EXPIRED_MESSAGE)

  async def test_answers_409_and_parks_nothing_when_the_row_left_pending_before_the_flip(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    connection = await world.staged()

    async def superseded() -> None:
      await connect.park_handshake(world.session, connection, "Superseded by new connection attempt")

    before_the_flip(monkeypatch, superseded)
    response = await verify(world, connection)
    assert response.status_code == 409
    assert "code" not in body_of(response)
    assert (await world.stored(connection))["error_message"] == "Superseded by new connection attempt"
    assert world.emit.wire() == []

  async def test_logs_a_park_that_fails_and_still_says_the_attempt_expired(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    connection = await world.staged(created_at=datetime.now(UTC) - timedelta(minutes=16))

    async def refused(session: AsyncSession, *_args: object) -> None:
      async with session.begin_nested():
        await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(connect, "park_handshake", refused)
    response = await verify(world, connection)
    assert (response.status_code, body_of(response)["code"]) == (409, "expired")
    message, fields = world.log.calls["error"][0]
    assert message == "[woocommerce] Failed to park a handshake"
    assert (fields["connection_id"], fields["code"]) == (str(connection), "22012")


class TestAuthorizeUrl:
  def test_the_browser_returns_to_the_initiating_origin_and_the_server_callback_is_canonical(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "API_BASE_URL", "https://api.canonical.example/")
    url = urlsplit(connect.build_authorize_url(STORE, "state-1", "https://app.testbrand.example"))
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{STORE}/wc-auth/v1/authorize"
    assert parse_qs(url.query) == {
      "app_name": ["Fortknox"],
      "scope": ["read"],
      "user_id": ["state-1"],
      "return_url": ["https://app.testbrand.example/extensions/woocommerce/return"],
      "callback_url": ["https://api.canonical.example/extensions/woocommerce/callback"],
    }


class TestHandshakeExpiry:
  def test_false_inside_the_ttl_and_true_past_it(self) -> None:
    now = datetime(2026, 9, 7, 12, tzinfo=UTC)
    second = timedelta(seconds=1)
    assert connect.is_handshake_expired(now - connect.HANDSHAKE_TTL + second, now) is False
    assert connect.is_handshake_expired(now - connect.HANDSHAKE_TTL - second, now) is True


class TestKeySuffixProof:
  @pytest.mark.parametrize("typed", ["1a2b3c4", "***1a2b3c4", "\u20261A2B3C4 ", " 1a2b 3c4", "\ufeff1a2b3c4"])
  def test_takes_the_suffix_as_the_store_admin_shows_it(self, typed: str) -> None:
    assert connect.normalize_key_suffix(typed) == SUFFIX

  @pytest.mark.parametrize("typed", ["", "1a2b3c", "01a2b3c4", "\x1c1a2b3c4", KEY])
  def test_refuses_anything_but_the_shown_number_of_characters(self, typed: str) -> None:
    assert connect.normalize_key_suffix(typed) is None

  def test_matches_only_the_last_characters_of_the_staged_key(self) -> None:
    assert connect.key_suffix_matches(KEY, SUFFIX)
    # The start of the key, or any other 7 characters of it, is no proof.
    assert not any(connect.key_suffix_matches(KEY, suffix) for suffix in ("1a2b3c5", "ck_0123", "0123456", "1a2b3c"))


@pytest.mark.asyncio
class TestHandshakeRows:
  async def test_parks_only_that_still_pending_row(self, world: World) -> None:
    staged = {"store_name": "Testbutiken", "currency": "SEK", "prices_include_tax": True, "wc_version": "9.9.5", "key_permissions": "read"}
    connection, other = await world.staged(**staged), await world.staged(**staged)
    live = await world.connect()
    for connection_id in (connection, live):
      await connect.park_handshake(world.session, connection_id, "Skälet.")
    await assert_parked(world, connection, "Skälet.")
    assert ((await world.stored(other))["status"], (await world.stored(live))["status"]) == ("pending", "active")

  async def test_flips_only_a_pending_row_with_both_signals_inside_the_ttl(self, world: World) -> None:
    now = datetime.now(UTC)
    proven = {"browser_confirmed_at": now, "error_message": "gammalt fel"}
    connection = await world.staged(**proven)
    result = await connect.activate_if_complete(world.session, connection, now)
    assert result == connect.ActivationResult(
      "activated", connection={"id": str(connection), "company_id": str(world.company), "user_id": str(world.user.id), "store_url": STORE}
    )
    stored = await world.stored(connection)
    assert (stored["status"], stored["transaction_sync_enabled"], stored["oauth_state"], stored["error_message"]) == ("active", True, None, None)
    # The order cursor starts at the connection moment (#2631).
    assert stored["connected_at"] is not None
    assert stored["last_order_synced_at"] == stored["connected_at"]

  @pytest.mark.parametrize(
    "missing",
    [
      {"consumer_key_encrypted": None},
      {"consumer_secret_encrypted": None},
      {"browser_confirmed_at": None},
      {"status": "error"},
      {"created_at": datetime(2026, 9, 7, tzinfo=UTC)},
    ],
    ids=lambda columns: next(iter(columns)),
  )
  async def test_reports_incomplete_when_a_signal_is_missing(self, world: World, missing: dict[str, Any]) -> None:
    connection = await world.staged(**{"browser_confirmed_at": datetime.now(UTC), **missing})
    before = await world.stored(connection)
    assert await connect.activate_if_complete(world.session, connection) == connect.ActivationResult("incomplete")
    assert await world.stored(connection) == before

  async def test_tells_the_one_active_per_store_conflict_from_other_failures(self, world: World) -> None:
    await world.connect()
    connection = await world.staged(browser_confirmed_at=datetime.now(UTC))
    conflict = await connect.activate_if_complete(world.session, connection)
    assert (conflict.outcome, (conflict.error or {})["code"]) == ("conflict", "23505")
    failed = await connect.activate_if_complete(world.session, "not-a-uuid")
    assert (failed.outcome, (failed.error or {})["code"]) == ("failed", "22P02")

  async def test_the_sweep_parks_only_pending_rows_older_than_the_ttl(self, world: World) -> None:
    now = datetime.now(UTC)
    stale = [await world.staged(created_at=now - connect.HANDSHAKE_TTL - timedelta(seconds=second)) for second in (1, 60)]
    fresh = await world.staged(created_at=now - connect.HANDSHAKE_TTL + timedelta(seconds=1))
    live = await world.connect(created_at=now - timedelta(days=1))
    assert await connect.expire_stale_handshakes(world.session, now) == connect.StaleSweep(2)
    for connection in stale:
      await assert_parked(world, connection, connect.HANDSHAKE_EXPIRED_MESSAGE)
    assert ((await world.stored(fresh))["status"], (await world.stored(live))["status"]) == ("pending", "active")

  async def test_the_sweep_surfaces_a_database_error_without_raising(self, world: World) -> None:
    await world.session.execute(text("ALTER TABLE woocommerce_connections RENAME TO woocommerce_connections_gone"))
    sweep = await connect.expire_stale_handshakes(world.session)
    assert (sweep.expired, (sweep.error or {})["code"]) == (0, "42P01")
