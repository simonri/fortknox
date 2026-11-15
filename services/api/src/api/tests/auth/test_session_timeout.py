"""Accounted's src/lib/auth/__tests__/session-timeout.test.ts against api.auth.session_timeout and
src/app/api/auth/heartbeat/__tests__/route.test.ts against GET/POST /auth/heartbeat.

The environment keys are Fortknox's names for Accounted's (NEXT_PUBLIC_SESSION_IDLE_TIMEOUT_MS is
SESSION_IDLE_TIMEOUT_MS, ...). The heartbeat's cookie is the Redis slot of (user, Auth0 session); the TS's mocked
preference read is a real user_preferences row, and its read failure a raising read.
"""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.auth import session_endpoints, session_gate
from api.auth.identity import InMemoryIdentityProvider
from api.auth.schemas import UserInfo
from api.auth.session_timeout import (
  SessionTimeoutConfig,
  api_request_skips_session_timeout,
  create_session_timeout_state,
  evaluate_session_timeout,
  fetch_auto_logout_preference,
  get_session_timeout_config,
  now_ms,
  session_state_matches_user,
  session_state_needs_remint,
  session_timeout_store,
  sign_session_timeout_state,
  to_session_timeout_client_state,
  verify_session_timeout_state,
)
from api.common.route_context import request_user
from api.models.user import User
from api.settings import settings
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SIGNING_ENV = {"SESSION_TIMEOUT_SECRET": "test-session-timeout-secret"}


def state(**kwargs: Any) -> dict[str, Any]:
  args = {"user_id": "user-1", "session_id": "session-1", "method": "password", "auto_logout": True, "now": 1000} | kwargs
  return create_session_timeout_state(**args)


# ── session-timeout.test.ts ──────────────────────────────────────────────────────────────────────────────────


class TestConfiguration:
  def test_uses_banking_style_defaults_for_hosted_deployments(self) -> None:
    assert get_session_timeout_config({}) == SessionTimeoutConfig(True, 30 * 60 * 1000, 12 * 60 * 60 * 1000, 2 * 60 * 1000, False)

  def test_is_disabled_by_default_for_self_hosted_deployments(self) -> None:
    assert get_session_timeout_config({"SELF_HOSTED": "true"}) == SessionTimeoutConfig(False, 0, 0, 0, False)

  def test_allows_self_hosted_deployments_to_opt_in_and_bounds_the_warning(self) -> None:
    config = get_session_timeout_config({"SELF_HOSTED": "true", "SESSION_IDLE_TIMEOUT_MS": "60000", "SESSION_WARNING_MS": "120000"})
    assert config == SessionTimeoutConfig(True, 60000, 0, 60000, False)

  def test_warns_when_only_the_absolute_limit_is_enabled(self) -> None:
    config = get_session_timeout_config({"SELF_HOSTED": "true", "SESSION_ABSOLUTE_TIMEOUT_MS": "60000", "SESSION_WARNING_MS": "10000"})
    assert config == SessionTimeoutConfig(True, 0, 60000, 10000, False)

  def test_reads_the_force_all_override(self) -> None:
    assert get_session_timeout_config({"SESSION_TIMEOUT_FORCE_ALL": "true"}).enforce_for_all is True

  def test_ignores_negative_and_non_integer_overrides(self) -> None:
    config = get_session_timeout_config({"SESSION_IDLE_TIMEOUT_MS": "-1", "SESSION_ABSOLUTE_TIMEOUT_MS": "12.5"})
    assert (config.idle_timeout_ms, config.absolute_timeout_ms) == (30 * 60 * 1000, 12 * 60 * 60 * 1000)


class TestSignedState:
  def test_round_trips_an_authentic_state(self) -> None:
    original = state(method="bankid")
    signed = sign_session_timeout_state(original, SIGNING_ENV)
    assert signed is not None
    assert verify_session_timeout_state(signed, SIGNING_ENV) == original

  def test_returns_none_instead_of_throwing_when_no_signing_secret_is_configured(self) -> None:
    assert sign_session_timeout_state(state(), {}) is None

  def test_rejects_payload_and_signature_tampering(self) -> None:
    signed = sign_session_timeout_state(state(), SIGNING_ENV)
    assert signed is not None
    payload, signature = signed.split(".")
    assert verify_session_timeout_state(f"{payload}x.{signature}", SIGNING_ENV) is None
    assert verify_session_timeout_state(f"{payload}.{signature[:-1]}x", SIGNING_ENV) is None

  def test_binds_state_to_both_the_user_and_session(self) -> None:
    s = state()
    assert session_state_matches_user(s, "user-1", "session-1") is True
    assert session_state_matches_user(s, "user-2", "session-1") is False
    assert session_state_matches_user(s, "user-1", "session-2") is False

  def test_treats_an_unresolved_current_session_id_as_a_mismatch_for_bound_state(self) -> None:
    bound, unbound = state(), state(session_id=None)
    assert session_state_matches_user(bound, "user-1", None) is False
    assert session_state_matches_user(unbound, "user-1", None) is True
    assert session_state_matches_user(unbound, "user-1", "session-2") is True


CONFIG = SessionTimeoutConfig(enabled=True, idle_timeout_ms=30_000, absolute_timeout_ms=60_000, warning_ms=10_000, enforce_for_all=False)


class TestExpiry:
  def test_uses_inclusive_boundaries_and_gives_absolute_expiry_precedence(self) -> None:
    s = {**state(), "lastActivityAt": 31_000}
    assert evaluate_session_timeout(s, CONFIG, 60_999) is None
    assert evaluate_session_timeout(s, CONFIG, 61_000) == "absolute"

  def test_expires_an_otherwise_valid_session_after_the_idle_limit(self) -> None:
    s = state(session_id=None)
    assert evaluate_session_timeout(s, CONFIG, 30_999) is None
    assert evaluate_session_timeout(s, CONFIG, 31_000) == "idle"


def make_state(auto_logout: bool) -> dict[str, Any]:
  return state(session_id=None, auto_logout=auto_logout)


class TestOptInGating:
  def test_never_expires_a_session_that_has_not_opted_in(self) -> None:
    assert evaluate_session_timeout(make_state(False), CONFIG, 10_000_000) is None

  def test_expires_an_opted_in_session_normally(self) -> None:
    assert evaluate_session_timeout(make_state(True), CONFIG, 61_000) == "absolute"

  def test_lets_enforce_for_all_override_the_opt_out(self) -> None:
    forced = SessionTimeoutConfig(True, 30_000, 60_000, 10_000, True)
    assert evaluate_session_timeout(make_state(False), forced, 61_000) == "absolute"

  def test_treats_a_pre_toggle_state_as_authentic_but_needing_a_remint(self) -> None:
    legacy = make_state(True)
    del legacy["autoLogout"]
    signed = sign_session_timeout_state(legacy, SIGNING_ENV)
    assert verify_session_timeout_state(signed, SIGNING_ENV) == legacy
    assert session_state_needs_remint(legacy) is True
    assert session_state_needs_remint(make_state(False)) is False
    assert evaluate_session_timeout(legacy, CONFIG, 10_000_000) is None

  def test_reports_the_client_state_as_enabled_only_when_enforced(self) -> None:
    assert to_session_timeout_client_state(make_state(True), CONFIG, 2000)["enabled"] is True
    assert to_session_timeout_client_state(make_state(False), CONFIG, 2000)["enabled"] is False
    forced = SessionTimeoutConfig(True, 30_000, 60_000, 10_000, True)
    assert to_session_timeout_client_state(make_state(False), forced, 2000)["enabled"] is True
    disabled = SessionTimeoutConfig(False, 30_000, 60_000, 10_000, False)
    assert to_session_timeout_client_state(make_state(True), disabled, 2000)["enabled"] is False


class TestFetchAutoLogoutPreference:
  @pytest.mark.asyncio
  async def test_returns_the_stored_opt_in(self, session: AsyncSession, user: User) -> None:
    await session.execute(text("INSERT INTO user_preferences (user_id, auto_logout) VALUES (:u, true)"), {"u": user.id})
    assert await fetch_auto_logout_preference(session, user.id) is True
    await session.execute(text("UPDATE user_preferences SET auto_logout = false WHERE user_id = :u"), {"u": user.id})
    assert await fetch_auto_logout_preference(session, user.id) is False

  @pytest.mark.asyncio
  async def test_treats_a_missing_row_as_a_definitive_opt_out(self, session: AsyncSession, user: User) -> None:
    assert await fetch_auto_logout_preference(session, user.id) is False

  @pytest.mark.asyncio
  async def test_returns_none_unknown_on_a_failed_read(self, session: AsyncSession) -> None:
    # A value the query cannot take: the read fails, and the answer is "unknown", never a fail-open False.
    assert await fetch_auto_logout_preference(session, "not-a-uuid") is None


class TestApiExclusions:
  def test_only_lets_bearer_authenticated_machine_surfaces_bypass_timeouts(self) -> None:
    assert api_request_skips_session_timeout("/api/v1/companies/c1/invoices", True) is True
    assert api_request_skips_session_timeout("/api/v1/companies/c1/invoices", False) is False
    assert api_request_skips_session_timeout("/api/invoices", True) is False
    assert api_request_skips_session_timeout("/api/mcp-oauth/token", False) is True
    assert api_request_skips_session_timeout("/api/health", False) is True


# ── heartbeat/route.test.ts ──────────────────────────────────────────────────────────────────────────────────

HEARTBEAT_USER = UserInfo(sub="auth0|test-user", email="test@example.com", session_id="session-1")


@pytest.fixture
def heartbeat_env(monkeypatch: pytest.MonkeyPatch, idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "SESSION_TIMEOUT_SECRET", "heartbeat-test-secret")
  monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", "30000")
  monkeypatch.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", "60000")
  monkeypatch.setattr(settings, "SESSION_WARNING_MS", "10000")


@pytest_asyncio.fixture
async def hb(app: FastAPI, client: httpx.AsyncClient, user: User, heartbeat_env: None) -> AsyncIterator[httpx.AsyncClient]:
  previous = app.dependency_overrides[request_user]
  app.dependency_overrides[request_user] = lambda: HEARTBEAT_USER
  yield client
  app.dependency_overrides[request_user] = previous
  await session_timeout_store.clear_user(str(user.id))


async def set_state(
  user: User, *, started_at: int | None = None, last_activity_at: int | None = None, session_id: str = "session-1", auto_logout: bool = True
) -> dict[str, Any]:
  s = create_session_timeout_state(user_id=str(user.id), session_id=session_id, method="password", auto_logout=auto_logout, now=started_at or now_ms())
  if last_activity_at is not None:
    s["lastActivityAt"] = last_activity_at
  await session_timeout_store.set(str(user.id), "session-1", sign_session_timeout_state(s) or "")
  return s


async def stored(user: User) -> dict[str, Any] | None:
  return verify_session_timeout_state(await session_timeout_store.get(str(user.id), "session-1"))


async def set_preference(session: AsyncSession, user: User, auto_logout: bool) -> None:
  await session.execute(text("INSERT INTO user_preferences (user_id, auto_logout) VALUES (:u, :a)"), {"u": user.id, "a": auto_logout})


class TestHeartbeat:
  @pytest.mark.asyncio
  async def test_returns_the_server_authoritative_state_without_extending_it_on_get(self, hb: httpx.AsyncClient, user: User) -> None:
    s = await set_state(user)
    before = await session_timeout_store.get(str(user.id), "session-1")
    res = await hb.get("/auth/heartbeat")
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["enabled"], data["startedAt"], data["lastActivityAt"]) == (True, s["startedAt"], s["lastActivityAt"])
    assert await session_timeout_store.get(str(user.id), "session-1") == before

  @pytest.mark.asyncio
  async def test_advances_activity_and_rotates_the_signed_state_on_post(self, hb: httpx.AsyncClient, user: User) -> None:
    s = await set_state(user, started_at=now_ms() - 1000)
    res = await hb.post("/auth/heartbeat")
    assert res.status_code == 200
    rotated = await stored(user)
    assert rotated is not None
    assert rotated["startedAt"] == s["startedAt"]
    assert rotated["lastActivityAt"] > s["lastActivityAt"]

  @pytest.mark.asyncio
  async def test_rejects_an_expired_state(self, hb: httpx.AsyncClient, user: User) -> None:
    now = now_ms()
    await set_state(user, started_at=now - 60_000, last_activity_at=now - 1)
    res = await hb.get("/auth/heartbeat")
    assert res.status_code == 401
    assert res.headers["x-session-timeout-reason"] == "absolute"
    # The session gate (Accounted's proxy) runs in front of every API route and answers first, with its own body.
    assert res.json() == {
      "error": {
        "code": "SESSION_EXPIRED",
        "message": "Sessionen har upphört av säkerhetsskäl.",
        "message_en": "The session expired for security reasons.",
        "reason": "absolute",
      }
    }
    assert res.headers["cache-control"] == "no-store"

  @pytest.mark.asyncio
  async def test_initializes_fresh_state_for_a_missing_or_mismatched_state(self, hb: httpx.AsyncClient, user: User) -> None:
    missing = await hb.get("/auth/heartbeat")
    assert missing.status_code == 200
    initialized = await stored(user)
    assert initialized is not None
    assert (initialized["userId"], initialized["sessionId"]) == (str(user.id), "session-1")

    await set_state(user, session_id="another-session")
    mismatch = await hb.get("/auth/heartbeat")
    assert mismatch.status_code == 200
    reminted = await stored(user)
    assert reminted is not None and reminted["sessionId"] == "session-1"

  @pytest.mark.asyncio
  async def test_reports_enabled_false_and_never_expires_an_opted_out_session(self, hb: httpx.AsyncClient, user: User, session: AsyncSession) -> None:
    await set_preference(session, user, False)
    now = now_ms()
    await set_state(user, started_at=now - 120_000, last_activity_at=now - 120_000, auto_logout=False)
    res = await hb.get("/auth/heartbeat")
    assert res.status_code == 200
    assert res.json()["data"]["enabled"] is False

  @pytest.mark.asyncio
  async def test_upgrades_a_pre_toggle_state_in_place_keeping_its_timers(self, hb: httpx.AsyncClient, user: User, session: AsyncSession) -> None:
    await set_preference(session, user, True)
    started_at = now_ms() - 5_000
    legacy = create_session_timeout_state(user_id=str(user.id), session_id="session-1", method="password", auto_logout=True, now=started_at)
    del legacy["autoLogout"]
    await session_timeout_store.set(str(user.id), "session-1", sign_session_timeout_state(legacy) or "")
    res = await hb.get("/auth/heartbeat")
    assert res.status_code == 200
    upgraded = await stored(user)
    assert upgraded is not None
    assert (upgraded["startedAt"], upgraded["autoLogout"]) == (started_at, True)

  @pytest.mark.asyncio
  async def test_answers_without_persisting_a_snapshot_when_the_preference_read_fails(
    self, hb: httpx.AsyncClient, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failed(session: AsyncSession, user_id: object) -> None:
      return None

    monkeypatch.setattr(session_endpoints, "fetch_auto_logout_preference", failed)
    # The session gate in front reads the same preference (Accounted's proxy did too) and fails the same way.
    monkeypatch.setattr(session_gate, "fetch_auto_logout_preference", failed)
    res = await hb.get("/auth/heartbeat")
    assert res.status_code == 200
    assert res.json()["data"]["enabled"] is False
    assert await session_timeout_store.get(str(user.id), "session-1") is None

  @pytest.mark.asyncio
  async def test_passes_through_the_existing_authentication_error(self, hb: httpx.AsyncClient, app: FastAPI) -> None:
    app.dependency_overrides[request_user] = lambda: None
    assert (await hb.get("/auth/heartbeat")).status_code == 401
