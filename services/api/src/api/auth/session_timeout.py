"""Session idle and absolute timeouts (port of src/lib/auth/session-timeout.ts and the server constants of
session-timeout-shared.ts, ported early by auth.api.01).

Auto logout is opt-in per user (user_preferences.auto_logout) unless FORTKNOX_SESSION_TIMEOUT_FORCE_ALL is on.
Accounted kept the state (started, last activity, sign-in method, the opt-in snapshot) in a signed httpOnly cookie;
Fortknox keeps the same signed value server-side in Redis, one slot per (user, Auth0 session) (PLAN 4.4:
"last-activity in Redis"), so the heartbeat and the request gate read and write the slot where Accounted read and
wrote the cookie. The value keeps Accounted's HKDF-derived HMAC signature, so a slot written by anything but this
module is refused.

Environment (Fortknox names of Accounted's): FORTKNOX_SESSION_IDLE_TIMEOUT_MS, _ABSOLUTE_TIMEOUT_MS, _WARNING_MS,
FORTKNOX_SESSION_TIMEOUT_FORCE_ALL, FORTKNOX_SESSION_TIMEOUT_SECRET, and FORTKNOX_SELF_HOSTED (timeouts off by
default there).
"""

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import structlog
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger("auth/session-timeout")

SESSION_TIMEOUT_COOKIE = "gnubok-session-timeout"
SESSION_AUTH_METHOD_HINT_COOKIE = "gnubok-auth-method"
SESSION_TIMEOUT_REASON_HEADER = "x-session-timeout-reason"
# The /login `reason` for a session that ended other than by a timeout (signed out on another device, removed, its
# token refused): the gate sends it when a page request brings a session that is gone.
SESSION_ENDED_REASON = "ended"

type SessionAuthMethod = Literal["password", "bankid"]
type SessionTimeoutReason = Literal["idle", "absolute"]

DEFAULT_IDLE_TIMEOUT_MS = 30 * 60 * 1000
DEFAULT_ABSOLUTE_TIMEOUT_MS = 12 * 60 * 60 * 1000
DEFAULT_WARNING_MS = 2 * 60 * 1000
STATE_TTL_SECONDS = 365 * 24 * 60 * 60
SIGNING_CONTEXT = "accounted-session-timeout-v1:"
_MAX_SAFE_INTEGER = 2**53 - 1

# A state is the JSON object Accounted signed: version, userId, sessionId, startedAt, lastActivityAt, method and,
# from the opt-in toggle on, autoLogout.
type SessionTimeoutState = dict[str, Any]


def is_session_auth_method(value: object) -> bool:
  return value in ("password", "bankid")


@dataclass(frozen=True, slots=True)
class SessionTimeoutConfig:
  enabled: bool
  idle_timeout_ms: int
  absolute_timeout_ms: int
  warning_ms: int
  # Ignore the per-user opt-in and enforce for every session.
  enforce_for_all: bool


def _settings_env() -> dict[str, str | None]:
  from api.settings import settings

  return {
    "SELF_HOSTED": settings.SELF_HOSTED,
    "SESSION_IDLE_TIMEOUT_MS": settings.SESSION_IDLE_TIMEOUT_MS,
    "SESSION_ABSOLUTE_TIMEOUT_MS": settings.SESSION_ABSOLUTE_TIMEOUT_MS,
    "SESSION_WARNING_MS": settings.SESSION_WARNING_MS,
    "SESSION_TIMEOUT_FORCE_ALL": settings.SESSION_TIMEOUT_FORCE_ALL,
    "SESSION_TIMEOUT_SECRET": settings.SESSION_TIMEOUT_SECRET,
  }


def _parse_duration(value: str | None, fallback: int) -> int:
  if value is None or value.strip() == "":
    return fallback
  try:
    parsed = float(value.strip()) if value.strip() else float("nan")
  except ValueError:
    return fallback
  if not parsed.is_integer() or abs(parsed) > _MAX_SAFE_INTEGER or parsed < 0:
    return fallback
  return int(parsed)


def get_session_timeout_config(env: Mapping[str, str | None] | None = None) -> SessionTimeoutConfig:
  env = _settings_env() if env is None else env
  default_timeout = 0 if env.get("SELF_HOSTED") == "true" else None
  idle = _parse_duration(env.get("SESSION_IDLE_TIMEOUT_MS"), DEFAULT_IDLE_TIMEOUT_MS if default_timeout is None else default_timeout)
  absolute = _parse_duration(env.get("SESSION_ABSOLUTE_TIMEOUT_MS"), DEFAULT_ABSOLUTE_TIMEOUT_MS if default_timeout is None else default_timeout)
  configured_warning = _parse_duration(env.get("SESSION_WARNING_MS"), DEFAULT_WARNING_MS)
  enabled_timeouts = [t for t in (idle, absolute) if t > 0]
  warning = min(configured_warning, *enabled_timeouts) if enabled_timeouts else 0
  return SessionTimeoutConfig(
    enabled=idle > 0 or absolute > 0,
    idle_timeout_ms=idle,
    absolute_timeout_ms=absolute,
    warning_ms=warning,
    enforce_for_all=env.get("SESSION_TIMEOUT_FORCE_ALL") == "true",
  )


def now_ms() -> int:
  return int(time.time() * 1000)


def create_session_timeout_state(
  *, user_id: str, session_id: str | None, method: SessionAuthMethod, auto_logout: bool, now: int | None = None
) -> SessionTimeoutState:
  current = now_ms() if now is None else now
  return {
    "version": 1,
    "userId": user_id,
    "sessionId": session_id,
    "startedAt": current,
    "lastActivityAt": current,
    "method": method,
    "autoLogout": auto_logout,
  }


def session_timeout_enforced(state: SessionTimeoutState, config: SessionTimeoutConfig) -> bool:
  return config.enabled and (state.get("autoLogout") is True or config.enforce_for_all)


async def fetch_auto_logout_preference(session: AsyncSession, user_id: UUID | str) -> bool | None:
  """The user's opt-in; a missing row is a definitive False, a FAILED read is None (callers must not persist a
  snapshot for an unknown preference)."""
  try:
    async with session.begin_nested():
      value = (await session.execute(text("SELECT auto_logout FROM user_preferences WHERE user_id = :u"), {"u": user_id})).scalar_one_or_none()
  except Exception as e:
    log.exception("[session-timeout] auto_logout preference read FAILED; enforcement undetermined for this request", error=repr(e))
    return None
  return value is True


def evaluate_session_timeout(state: SessionTimeoutState, config: SessionTimeoutConfig, now: int | None = None) -> SessionTimeoutReason | None:
  if not session_timeout_enforced(state, config):
    return None
  current = now_ms() if now is None else now
  if config.absolute_timeout_ms > 0 and current - state["startedAt"] >= config.absolute_timeout_ms:
    return "absolute"
  if config.idle_timeout_ms > 0 and current - state["lastActivityAt"] >= config.idle_timeout_ms:
    return "idle"
  return None


def _signing_secret(env: Mapping[str, str | None]) -> str:
  dedicated = (env.get("SESSION_TIMEOUT_SECRET") or "").strip()
  if dedicated:
    return dedicated
  raise ValueError("Session timeout enforcement requires SESSION_TIMEOUT_SECRET")


def _b64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(value: str) -> bytes | None:
  try:
    padded = value.replace("-", "+").replace("_", "/")
    padded += "=" * (-len(padded) % 4)
    return base64.b64decode(padded, validate=True)
  except (ValueError, TypeError):
    return None


def _signing_key(secret: str) -> bytes:
  # HKDF-derived with a purpose-bound info string, never the raw secret.
  return HKDF(algorithm=hashes.SHA256(), length=32, salt=bytes(32), info=SIGNING_CONTEXT.encode()).derive(secret.encode())


def _is_safe_int(value: object) -> bool:
  return isinstance(value, int) and not isinstance(value, bool) and abs(value) <= _MAX_SAFE_INTEGER


def _is_valid_state(value: object) -> bool:
  if not isinstance(value, dict):
    return False
  return (
    value.get("version") == 1
    and not isinstance(value.get("version"), bool)
    and isinstance(value.get("userId"), str)
    and len(value["userId"]) > 0
    and "sessionId" in value
    and (value["sessionId"] is None or isinstance(value["sessionId"], str))
    and _is_safe_int(value.get("startedAt"))
    and _is_safe_int(value.get("lastActivityAt"))
    and value.get("method") in ("password", "bankid")
    and ("autoLogout" not in value or isinstance(value["autoLogout"], bool))
    and value["startedAt"] > 0
    and value["lastActivityAt"] >= value["startedAt"]
  )


def sign_session_timeout_state(state: SessionTimeoutState, env: Mapping[str, str | None] | None = None) -> str | None:
  """`<payload>.<signature>`, or None (logged) when no signing secret is configured: a missing secret degrades the
  feature, it never fails authenticated requests."""
  env = _settings_env() if env is None else env
  try:
    payload = _b64url(json.dumps(state, separators=(",", ":"), ensure_ascii=False).encode())
    signature = hmac.new(_signing_key(_signing_secret(env)), f"{SIGNING_CONTEXT}{payload}".encode(), hashlib.sha256).digest()
    return f"{payload}.{_b64url(signature)}"
  except Exception as e:
    log.exception("[session-timeout] signing failed; timeout state not persisted", error=repr(e))
    return None


def verify_session_timeout_state(value: str | None, env: Mapping[str, str | None] | None = None) -> SessionTimeoutState | None:
  env = _settings_env() if env is None else env
  if not value:
    return None
  parts = value.split(".")
  if len(parts) != 2 or not parts[0] or not parts[1]:
    return None
  payload, signature = parts
  signature_bytes = _b64url_decode(signature)
  if signature_bytes is None:
    return None
  try:
    expected = hmac.new(_signing_key(_signing_secret(env)), f"{SIGNING_CONTEXT}{payload}".encode(), hashlib.sha256).digest()
  except ValueError:
    return None
  if not hmac.compare_digest(expected, signature_bytes):
    return None
  raw = _b64url_decode(payload)
  if raw is None:
    return None
  try:
    state = json.loads(raw.decode())
  except ValueError:
    return None
  return state if _is_valid_state(state) else None


def to_session_timeout_client_state(state: SessionTimeoutState, config: SessionTimeoutConfig, server_now: int | None = None) -> dict[str, Any]:
  return {
    "enabled": session_timeout_enforced(state, config),
    "idleTimeoutMs": config.idle_timeout_ms,
    "absoluteTimeoutMs": config.absolute_timeout_ms,
    "warningMs": config.warning_ms,
    "serverNow": now_ms() if server_now is None else server_now,
    "startedAt": state["startedAt"],
    "lastActivityAt": state["lastActivityAt"],
    "method": state["method"],
  }


def session_state_matches_user(state: SessionTimeoutState, user_id: str, session_id: str | None) -> bool:
  if state["userId"] != user_id:
    return False
  if state["sessionId"] is None:
    return True
  # Bound to a specific session: an unresolved current session is unknown, not a wildcard.
  if session_id is None:
    return False
  return state["sessionId"] == session_id


def session_state_needs_remint(state: SessionTimeoutState) -> bool:
  """Pre-toggle states carry no autoLogout snapshot: authentic, but re-minted (reading the preference)."""
  return "autoLogout" not in state


def api_request_skips_session_timeout(pathname: str, has_authorization_header: bool) -> bool:
  """Accounted's /api paths (prefix included): only bearer-authenticated machine surfaces and the probes bypass."""
  if pathname in ("/api/health", "/api/log") or pathname.startswith("/api/mcp-oauth/"):
    return True
  return has_authorization_header and (pathname.startswith(("/api/v1/", "/api/extensions/ext/mcp-server/mcp")))


# ── The Redis slot (Accounted's cookie) ────────────────────────────────────────────────────────────────────────


def _slot(user_id: str, session_id: str | None) -> str:
  return f"auth:{SESSION_TIMEOUT_COOKIE}:{user_id}:{session_id or '-'}"


class SessionTimeoutStore:
  """Get, set and clear the signed state of one (user, session). Each call opens its own Redis connection, so the
  store works from any event loop (requests, tests)."""

  async def get(self, user_id: str, session_id: str | None) -> str | None:
    from api.redis import create_redis

    redis = create_redis("app")
    try:
      return await redis.get(_slot(user_id, session_id))
    finally:
      await redis.aclose()

  async def set(self, user_id: str, session_id: str | None, value: str) -> None:
    from api.redis import create_redis

    redis = create_redis("app")
    try:
      await redis.set(_slot(user_id, session_id), value, ex=STATE_TTL_SECONDS)
    finally:
      await redis.aclose()

  async def clear(self, user_id: str, session_id: str | None) -> None:
    from api.redis import create_redis

    redis = create_redis("app")
    try:
      await redis.delete(_slot(user_id, session_id))
    finally:
      await redis.aclose()

  async def clear_user(self, user_id: str) -> None:
    """Accounted cleared the cookie of the requesting browser; the slots of every session of the user go, so the
    next request re-mints with the new preference."""
    from api.redis import create_redis

    redis = create_redis("app")
    try:
      keys = [key async for key in redis.scan_iter(match=f"auth:{SESSION_TIMEOUT_COOKIE}:{user_id}:*")]
      if keys:
        await redis.delete(*keys)
    finally:
      await redis.aclose()


session_timeout_store = SessionTimeoutStore()
