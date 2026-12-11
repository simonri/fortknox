"""API keys (port of src/lib/auth/api-keys.ts with the RPCs it and the settings routes call:
validate_and_increment_api_key, api_key_refusal, create_api_key_with_allowlist and replace_api_key_allowlist, all
python_service).

Keys are `gnubok_sk_<base64url of 32 random bytes>` (`gnubok_sk_test_...` for test keys), stored as their SHA-256
hex digest (the hash IS the stored credential and the lookup key: never change the algorithm). The prefixes are wire
identifiers (PLAN 1 decision 2).
"""

import base64
import hashlib
import hmac
import math
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.api_keys.scope_catalog import (
  ALL_SCOPES,
  API_KEY_SCOPES,
  DEFAULT_OAUTH_SCOPES,
  DEFAULT_SCOPES,
  SCOPE_GROUPS,
  STAGING_SCOPES,
  TOOL_COUNT_BY_SCOPE,
  TOOL_SCOPE_MAP,
  UNSCOPED_TOOLS,
  ApiKeyScope,
  argument_scope_for,
  find_stage_approve_conflict,
  scope_kind,
  scope_satisfied,
)
from api.auth.oauth_partner_clients import partner_client_names, partner_slug_of

__all__ = [
  "ALL_SCOPES",
  "API_KEY_SCOPES",
  "DEFAULT_OAUTH_SCOPES",
  "DEFAULT_SCOPES",
  "SCOPE_GROUPS",
  "STAGING_SCOPES",
  "TOOL_COUNT_BY_SCOPE",
  "TOOL_SCOPE_MAP",
  "UNSCOPED_TOOLS",
  "ApiKeyScope",
  "argument_scope_for",
  "find_stage_approve_conflict",
  "scope_kind",
]

log = structlog.get_logger("auth/api-keys")

KEY_PREFIX = "gnubok_sk_"
REFRESH_TOKEN_PREFIX = "gnubok_rt_"

# The name of every key the MCP OAuth token route minted: the Hem checklist's "Anslut till Claude" marker, and
# reserved (the manual create route refuses it).
OAUTH_MCP_KEY_NAME = "MCP-klient (OAuth)"

# Seconds a rate-limited caller waits when the validation does not say: the window is a fixed one-minute tumbling
# window per key, so 60 is an exact upper bound for Retry-After. The limited row carries the real wait.
RATE_LIMIT_RETRY_AFTER_SECONDS = 60

type ApiKeyMode = Literal["live", "test"]


def _b64url(data: bytes) -> str:
  return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def validate_scopes(scopes: object) -> list[str] | None:
  """The known scopes of a requested list, in order; None for null, a non-list, or nothing valid."""
  if scopes is None or not isinstance(scopes, list):
    return None
  valid = [s for s in scopes if isinstance(s, str) and s in API_KEY_SCOPES]
  return valid or None


def hash_api_key(key: str) -> str:
  """SHA-256, deliberately (a 256-bit random secret, on the hot path of every MCP request)."""
  return hashlib.sha256(key.encode()).hexdigest()


def generate_api_key(mode: ApiKeyMode = "live") -> tuple[str, str, str]:
  """(key, hash, prefix). Test keys carry a cosmetic `test_` infix; the stored prefix is the first 18 characters."""
  random = _b64url(os.urandom(32))
  key = f"{KEY_PREFIX}test_{random}" if mode == "test" else f"{KEY_PREFIX}{random}"
  return key, hash_api_key(key), key[: len(KEY_PREFIX) + 8]


def generate_refresh_token() -> tuple[str, str]:
  token = f"{REFRESH_TOKEN_PREFIX}{_b64url(os.urandom(32))}"
  return token, hashlib.sha256(token.encode()).hexdigest()


def hash_refresh_token(token: str) -> str:
  return hashlib.sha256(token.encode()).hexdigest()


def is_refresh_token(token: str) -> bool:
  return token.startswith(REFRESH_TOKEN_PREFIX)


@dataclass(frozen=True, slots=True)
class RotatedCredentials:
  refresh_token: str
  refresh_hash: str
  key: str
  key_hash: str
  key_prefix: str


def derive_rotated_credentials(presented_refresh_token: str) -> RotatedCredentials:
  """The access key and refresh token a refresh token rotates into (crm#1043): derived from the presented token, so
  the same refresh token always rotates into the same pair and a client that retries a refresh gets back exactly what
  the first answer handed out (whether a replay is answered at all is rotate_mcp_refresh_token's call).

  HMAC-SHA256 under a purpose-scoped derivation of the server secret (the oauth-flow-crypto pattern): Accounted's
  SUPABASE_SERVICE_ROLE_KEY is FORTKNOX_CREDENTIALS_ENCRYPTION_KEY here, as for the oauth flows. Only the SHA-256 of
  each token is stored, as before."""
  from api.settings import settings

  secret = settings.CREDENTIALS_ENCRYPTION_KEY
  if not secret:
    raise ValueError("CREDENTIALS_ENCRYPTION_KEY is required")
  hmac_key = hashlib.sha256(("mcp-oauth-refresh-successor:v1:" + secret).encode()).digest()

  def derive(label: str) -> str:
    return _b64url(hmac.new(hmac_key, f"{label}:{presented_refresh_token}".encode(), hashlib.sha256).digest())

  refresh_token = f"{REFRESH_TOKEN_PREFIX}{derive('refresh')}"
  key = f"{KEY_PREFIX}{derive('access')}"
  return RotatedCredentials(
    refresh_token=refresh_token,
    refresh_hash=hash_refresh_token(refresh_token),
    key=key,
    key_hash=hash_api_key(key),
    # The same prefix length generate_api_key stores for the settings UI.
    key_prefix=key[: len(KEY_PREFIX) + 8],
  )


def extract_bearer_token(authorization: str | None) -> str | None:
  """The token of an `Authorization: Bearer <token>` header value, else None."""
  if not authorization or not authorization.startswith("Bearer "):
    return None
  return authorization[7:]


def has_scope(key_scopes: list[str], required: str) -> bool:
  """Held directly, or included in a broader scope the key holds (SCOPE_INCLUDED_IN)."""
  return scope_satisfied(key_scopes, required)


@dataclass(frozen=True, slots=True)
class ApiKeyServiceAccount:
  """The service account a key belongs to: its id, and its name, the actor label of every write the key makes. The
  key's user is the account's sponsor."""

  id: str
  name: str


# A refused key whose refusal has a code of its own, answered 403 by every door: its agent identity is paused, or its
# service account's sponsor is no longer an owner or admin of the company (or the company is archived).
type ApiKeyRefusalCode = Literal["AGENT_PAUSED", "SERVICE_ACCOUNT_SUSPENDED"]


@dataclass(frozen=True, slots=True)
class ApiKeyRateLimit:
  """What a key over its per-minute limit is told, and whose key it is."""

  # Whole seconds until the key's window resets: 1..60.
  retry_after_seconds: int
  # The key's requests per minute; None when the row does not say.
  limit_per_minute: int | None
  api_key_id: str | None
  user_id: str | None
  company_id: str | None


@dataclass(frozen=True, slots=True)
class ApiKeyAuth:
  user_id: str
  # The key's default company; None only while its user has no company at all (bound on first validation after).
  company_id: str | None
  api_key_id: str | None
  api_key_name: str | None
  scopes: list[str]
  mode: ApiKeyMode
  # SEK ceiling on what the key may commit without human approval; None is "no limit".
  unattended_commit_limit: Decimal | None
  # None: every non-archived membership is reachable; else the listed company ids.
  allowed_company_ids: list[str] | None
  # Companies of the allowlist where the key may only read; None when there are none.
  read_only_company_ids: list[str] | None
  # The service account the key belongs to; None for a person's key. Such a key reaches exactly the account's company.
  service_account: ApiKeyServiceAccount | None = None
  # The agent identity the key belongs to (agent_identities): one per OAuth connector and sponsor, manual key or
  # service account.
  agent_identity_id: str | None = None
  # The OAuth client that minted the key (api_keys.client): a built-in provider such as 'claude', 'registered:<id>'
  # or 'partner:<slug>'; None for manual and service-account keys and OAuth keys older than the column.
  client: str | None = None
  # The name a registered or partner client goes by in the records; None for every other key.
  client_name: str | None = None


@dataclass(frozen=True, slots=True)
class ApiKeyError:
  error: str
  status: int
  code: ApiKeyRefusalCode | None = None
  rate_limit: ApiKeyRateLimit | None = None


# What a connector is called in the records, by the provider that minted its key (api_keys.client).
CONNECTOR_LABELS: dict[str, str] = {
  "claude": "Claude (Anthropic)",
  "chatgpt": "ChatGPT (OpenAI)",
  "grok": "Grok (xAI)",
  "copilot": "Copilot Studio (Microsoft)",
  "cursor": "Cursor",
  "squidler": "Squidler",
  "celemine": "Celemine",
  "flytt_extension": "Flytta till Fortknox",
  "native_app": "App",
}


@dataclass(frozen=True, slots=True)
class CredentialActor:
  type: Literal["service_account", "mcp_oauth", "api_key"]
  label: str
  user_id: str | None = None
  unattended_commit_limit: Decimal | None = None


def credential_actor(
  *,
  service_account: ApiKeyServiceAccount | None,
  user_id: str | None = None,
  api_key_name: str | None = None,
  client: str | None = None,
  client_name: str | None = None,
  unattended_commit_limit: Decimal | None = None,
) -> CredentialActor:
  """WHO a validated key acts as, the same way in every record it writes: a service account's key as
  `service_account` with the account's name, a key minted by the OAuth sign-in as `mcp_oauth` with its client's name
  (told by its client or, older than that column, by the reserved name), any other key as `api_key` with its own
  name. The key's unattended ceiling and its user ride along when it has them."""
  if service_account is not None:
    return CredentialActor("service_account", service_account.name, user_id or None, unattended_commit_limit)
  if client or api_key_name == OAUTH_MCP_KEY_NAME:
    label = client_name if client_name is not None else (CONNECTOR_LABELS.get(client) if client else None)
    return CredentialActor("mcp_oauth", label if label is not None else OAUTH_MCP_KEY_NAME, user_id or None, unattended_commit_limit)
  return CredentialActor("api_key", api_key_name if api_key_name is not None else "Unnamed API key", user_id or None, unattended_commit_limit)


def allowlist_reaches_company(allowed_company_ids: list[str] | None, company_id: str) -> bool:
  """Whether a key's company allowlist lets it into a company: no list reaches every company its user is a live
  member of (membership is the caller's own check), a list only the companies on it, compared without case. A list
  that is present and empty reaches nothing."""
  if allowed_company_ids is None:
    return True
  wanted = company_id.lower()
  return any(i.lower() == wanted for i in allowed_company_ids)


def _parse_allowed_company_ids(value: object) -> list[str] | None | Literal["invalid"]:
  if value is None:
    return None
  if not isinstance(value, list):
    return "invalid"
  ids = [str(i) for i in value if isinstance(i, str | UUID) and str(i)]
  return ids or "invalid"


def _parse_read_only_company_ids(value: object, allowed: list[str] | None) -> list[str] | None | Literal["invalid"]:
  if value is None:
    return None
  if not isinstance(value, list) or allowed is None:
    return "invalid"
  ids = [str(i) for i in value if isinstance(i, str | UUID) and str(i)]
  if not ids:
    return "invalid"
  permitted = {i.lower() for i in allowed}
  return ids if all(i.lower() in permitted for i in ids) else "invalid"


def _parse_unattended_commit_limit(value: object) -> Decimal | None:
  """None unless a finite number strictly above zero (fails OPEN: a blip must never block every commit). Decimal,
  as money is everywhere (numeric(14,2) in the column)."""
  if value is None or isinstance(value, bool):
    return None
  try:
    if isinstance(value, Decimal):
      parsed = value
    elif isinstance(value, int):
      parsed = Decimal(value)
    elif isinstance(value, float):
      parsed = Decimal(repr(value))
    elif isinstance(value, str):
      parsed = Decimal(value.strip()) if value.strip() else Decimal(0)
    else:
      return None
  except (InvalidOperation, ValueError):
    return None
  if not parsed.is_finite() or parsed <= 0:
    return None
  return parsed


async def validate_and_increment_api_key(session: AsyncSession, key_hash: str) -> dict[str, Any] | None:
  """Port of the validate_and_increment_api_key RPC, to Redis plus a DB update (PLAN 4.4): the live key (or a
  just-rotated previous key inside its grace window); refused while its agent identity is paused; a service account's
  key only while the account is active and only in its company; a person's key with its allowlist and the reachable
  default company; then the fixed one-minute window, counted atomically in Redis (ApiKeyWindow: open, count, or refuse
  when full, with the seconds left in it), and the row's last_used_at and window mirror updated. With Redis down the
  window falls back to the RPC's row-locked counter. None where the RPC returned no row (unknown, revoked, paused,
  suspended, membership gone)."""
  row = (
    await session.execute(
      text("""
        SELECT ak.id, ak.user_id, ak.company_id, ak.name, ak.rate_limit_rpm, ak.scopes, ak.mode, ak.unattended_commit_limit,
               ak.refresh_token_hash IS NOT NULL AS is_oauth, ak.service_account_id, ak.agent_identity_id, ak.client
          FROM api_keys ak
         WHERE ak.revoked_at IS NULL
           AND (ak.key_hash = :h
                OR (ak.previous_key_hash = :h AND ak.previous_key_expires_at IS NOT NULL AND ak.previous_key_expires_at > now()))
      """),
      {"h": key_hash},
    )
  ).first()
  if row is None:
    return None

  # A paused agent acts nowhere, whatever else the key may do: no row, and nothing counted (403 AGENT_PAUSED upstream,
  # see api_key_refusal).
  if row.agent_identity_id is not None:
    paused = (
      await session.execute(
        text("SELECT EXISTS (SELECT 1 FROM agent_identities ai WHERE ai.id = :i AND ai.paused_at IS NOT NULL)"), {"i": row.agent_identity_id}
      )
    ).scalar_one()
    if paused:
      return None

  company_id = row.company_id
  service_account_name: str | None = None
  allowed: list[Any] | None
  read_only: list[Any] | None
  if row.service_account_id is not None:
    # A service account acts only while it is active and only in its own company; its sponsor is the key's user
    # (api_keys_guard_service_account keeps it so), checked again so a broken row fails closed.
    account = (
      await session.execute(
        text("""
          SELECT sa.company_id, sa.name FROM service_accounts sa
           WHERE sa.id = :sa AND sa.sponsor_user_id = :u AND service_account_is_active(sa.id)
        """),
        {"sa": row.service_account_id, "u": row.user_id},
      )
    ).first()
    if account is None:
      return None
    company_id, service_account_name = account.company_id, account.name
    allowed = [company_id]
    read_only_here = (
      await session.execute(
        text("SELECT EXISTS (SELECT 1 FROM api_key_companies akc WHERE akc.api_key_id = :id AND akc.company_id = :c AND akc.access = 'read')"),
        {"id": row.id, "c": company_id},
      )
    ).scalar_one()
    read_only = [company_id] if read_only_here else None
  else:
    lists = (
      await session.execute(
        text("""
          SELECT array_agg(akc.company_id ORDER BY akc.created_at, akc.company_id),
                 array_agg(akc.company_id ORDER BY akc.created_at, akc.company_id) FILTER (WHERE akc.access = 'read')
            FROM api_key_companies akc
           WHERE akc.api_key_id = :id
        """),
        {"id": row.id},
      )
    ).one()
    allowed, read_only = lists[0], lists[1]

    # A restricted key's default must be reachable: outside the allowlist, absent, or no longer a live membership,
    # the first allowed company the user is still a live member of takes its place; none left reads as unknown.
    if allowed is not None and (company_id is None or company_id not in allowed or not await _is_live_member(session, row.user_id, company_id)):
      company_id = (
        await session.execute(
          text("""
            SELECT akc.company_id
              FROM api_key_companies akc
              JOIN company_members cm ON cm.company_id = akc.company_id AND cm.user_id = :u
              JOIN companies c ON c.id = akc.company_id AND c.archived_at IS NULL
             WHERE akc.api_key_id = :id
             ORDER BY akc.created_at, akc.company_id
             LIMIT 1
          """),
          {"u": row.user_id, "id": row.id},
        )
      ).scalar_one_or_none()
      if company_id is None:
        return None

    # A key outlives neither its membership nor the company. An OAuth connection without allowlist rows is unbound
    # instead of refused (the lazy bind attaches it to the user's active company); a manual key fails closed.
    if company_id is not None and not await _is_live_member(session, row.user_id, company_id):
      if not row.is_oauth or allowed is not None:
        return None
      await session.execute(text("UPDATE api_keys SET company_id = NULL WHERE id = :id"), {"id": row.id})
      company_id = None

  result = {
    "user_id": row.user_id,
    "company_id": company_id,
    "api_key_id": row.id,
    "api_key_name": row.name,
    "rate_limited": False,
    "scopes": row.scopes,
    "mode": row.mode,
    "unattended_commit_limit": row.unattended_commit_limit,
    "allowed_company_ids": allowed,
    "read_only_company_ids": read_only,
    "service_account_id": row.service_account_id,
    "service_account_name": service_account_name,
    "agent_identity_id": row.agent_identity_id,
    "client": row.client,
    "rate_limit_per_minute": row.rate_limit_rpm,
    "retry_after_seconds": None,
  }
  hit = await api_key_window.hit(str(row.id))
  if hit is None:
    # Redis unreachable: the RPC's own window on the row, under the row lock, so the limit still holds.
    window = (
      await session.execute(
        text("""
          SELECT request_count,
                 rate_limit_window_start IS NULL OR rate_limit_window_start < now() - interval '1 minute' AS window_expired,
                 LEAST(60, GREATEST(1, ceil(extract(epoch FROM (rate_limit_window_start + interval '1 minute' - now())))))::integer
                   AS retry_after
            FROM api_keys WHERE id = :id FOR UPDATE
        """),
        {"id": row.id},
      )
    ).one()
    if window.window_expired:
      count = 1
    elif window.request_count >= row.rate_limit_rpm:
      return {**result, "rate_limited": True, "retry_after_seconds": window.retry_after}
    else:
      count = window.request_count + 1
  else:
    count, remaining_ms = hit
    if count > row.rate_limit_rpm:
      return {**result, "rate_limited": True, "retry_after_seconds": min(60, max(1, math.ceil(remaining_ms / 1000)))}

  # The DB update: last_used_at and the row's window mirror (what the RPC wrote, and what the settings list reads).
  if count == 1:
    await session.execute(text("UPDATE api_keys SET request_count = 1, rate_limit_window_start = now(), last_used_at = now() WHERE id = :id"), {"id": row.id})
  else:
    await session.execute(text("UPDATE api_keys SET request_count = request_count + 1, last_used_at = now() WHERE id = :id"), {"id": row.id})
  return result


async def _is_live_member(session: AsyncSession, user_id: Any, company_id: Any) -> bool:
  return bool(
    (
      await session.execute(
        text("""
          SELECT EXISTS (SELECT 1 FROM company_members cm JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
                          WHERE cm.user_id = :u AND cm.company_id = :c)
        """),
        {"u": user_id, "c": company_id},
      )
    ).scalar_one()
  )


async def api_key_refusal(session: AsyncSession, key_hash: str) -> str | None:
  """Port of the api_key_refusal RPC: why a live key got no validation row when the reason has a code of its own (its
  agent paused, or its service account no longer active); None otherwise."""
  return (
    await session.execute(
      text("""
        SELECT CASE
                 WHEN ai.paused_at IS NOT NULL THEN 'AGENT_PAUSED'
                 WHEN ak.service_account_id IS NOT NULL AND NOT service_account_is_active(ak.service_account_id)
                   THEN 'SERVICE_ACCOUNT_SUSPENDED'
               END
          FROM api_keys ak
          LEFT JOIN agent_identities ai ON ai.id = ak.agent_identity_id
         WHERE ak.revoked_at IS NULL
           AND (ak.key_hash = :h
                OR (ak.previous_key_hash = :h AND ak.previous_key_expires_at IS NOT NULL AND ak.previous_key_expires_at > now()))
         LIMIT 1
      """),
      {"h": key_hash},
    )
  ).scalar_one_or_none()


class ApiKeyWindow:
  """The per-key fixed one-minute window in Redis (PLAN 4.4: validate_and_increment_api_key ported to Redis plus a
  DB update). A window opens with the first request and lasts 60 s, as the RPC's rate_limit_window_start did; `hit`
  counts the request atomically and returns the count inside the window with the milliseconds left in it, or None
  when Redis cannot be reached."""

  WINDOW_MS = 60_000
  # INCR, and open the window's expiry on the first hit, in one atomic step; answer the count and the window's PTTL.
  SCRIPT = "local c = redis.call('INCR', KEYS[1]) if c == 1 then redis.call('PEXPIRE', KEYS[1], ARGV[1]) end return {c, redis.call('PTTL', KEYS[1])}"

  @staticmethod
  def key(api_key_id: str) -> str:
    return f"api_keys:window:{api_key_id}"

  async def hit(self, api_key_id: str) -> tuple[int, int] | None:
    from api.redis import create_redis

    try:
      redis = create_redis("app")
      try:
        count, remaining_ms = await redis.eval(self.SCRIPT, 1, self.key(api_key_id), self.WINDOW_MS)
        return int(count), int(remaining_ms)
      finally:
        await redis.aclose()
    except Exception as e:
      log.warning("api key window unavailable; counting on the row", apiKeyId=api_key_id, error=repr(e))
      return None


api_key_window = ApiKeyWindow()


def _str(value: object) -> str | None:
  return None if value is None else str(value)


def _non_empty(value: object) -> str | None:
  """nonEmptyString: a non-empty string (a UUID column reads as its text), else None."""
  if isinstance(value, UUID):
    return str(value)
  return value if isinstance(value, str) and value else None


def _positive_integer(value: object) -> int | None:
  return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _parse_retry_after_seconds(value: object) -> int:
  """The limited row's wait, held to 1..60; the upper bound when the row has none."""
  seconds = _positive_integer(value)
  return RATE_LIMIT_RETRY_AFTER_SECONDS if seconds is None else min(seconds, RATE_LIMIT_RETRY_AFTER_SECONDS)


def _parse_service_account(account_id: object, name: object) -> ApiKeyServiceAccount | None:
  """The key's service account, or None for a person's key."""
  account = _non_empty(account_id)
  if account is None:
    return None
  return ApiKeyServiceAccount(id=account, name=name if isinstance(name, str) and name else "Service account")


CODED_REFUSALS: dict[str, str] = {
  "AGENT_PAUSED": "Agent paused: the person responsible for it can resume it under Settings in Fortknox",
  "SERVICE_ACCOUNT_SUSPENDED": "Service account suspended: its sponsor is no longer an owner or admin of the company",
}


async def _coded_refusal(session: AsyncSession, key_hash: str) -> ApiKeyError | None:
  """Why the validation answered no row, when the reason has a code of its own: the key is otherwise live, so the
  caller gets a structured 403 instead of the 401 an unknown key gets. One extra read, on the refusal path only; any
  failure falls back to the generic 401."""
  try:
    async with session.begin_nested():
      code = await api_key_refusal(session, key_hash)
  except Exception:
    return None
  if code == "AGENT_PAUSED" or code == "SERVICE_ACCOUNT_SUSPENDED":
    return ApiKeyError(CODED_REFUSALS[code], 403, code=code)
  return None


_REGISTERED_CLIENT = re.compile(r"registered:([0-9a-f-]{36})", re.IGNORECASE)


async def registered_client_name(session: AsyncSession, client: str | None) -> str | None:
  """The client's name in the records: a 'partner:<slug>' client by its partner's name (verified, so no suffix), a
  'registered:<id>' client by the name it gave itself. A failed read keeps the reserved name."""
  slug = partner_slug_of(client)
  if slug:
    return (await partner_client_names(session, [slug])).get(slug)
  hit = _REGISTERED_CLIENT.fullmatch(client) if client else None
  if not hit:
    return None
  try:
    async with session.begin_nested():
      name = (
        await session.execute(text("SELECT client_name FROM oauth_client_registrations WHERE id = CAST(:id AS uuid)"), {"id": hit.group(1)})
      ).scalar_one_or_none()
  except Exception:
    return None
  name = _non_empty(name)
  return f"{name} (registered client)" if name else None


async def validate_api_key(session: AsyncSession, key: str) -> ApiKeyAuth | ApiKeyError:
  """Validate an API key and count it against its rate limit. A key without scopes gets DEFAULT_SCOPES (read-only).
  A paused agent's or suspended service account's key is refused 403 with its code, a key over its limit 429 with
  the wait, anything else unknown 401."""
  if is_refresh_token(key):
    return ApiKeyError("Refresh token cannot be used as access token; exchange it at /api/mcp-oauth/token", 401)
  if not key.startswith(KEY_PREFIX):
    return ApiKeyError("Invalid API key format", 401)

  key_hash = hash_api_key(key)
  failed = False
  try:
    # A savepoint, so a failed lookup leaves the caller's transaction usable.
    async with session.begin_nested():
      row = await validate_and_increment_api_key(session, key_hash)
  except Exception as e:
    log.warning("validate_and_increment_api_key failed", error=repr(e))
    row, failed = None, True
  if not row:
    if not failed:
      refusal = await _coded_refusal(session, key_hash)
      if refusal is not None:
        return refusal
    return ApiKeyError("Invalid API key", 401)

  if row.get("rate_limited"):
    return ApiKeyError(
      "Rate limit exceeded",
      429,
      rate_limit=ApiKeyRateLimit(
        retry_after_seconds=_parse_retry_after_seconds(row.get("retry_after_seconds")),
        limit_per_minute=_positive_integer(row.get("rate_limit_per_minute")),
        api_key_id=_non_empty(row.get("api_key_id")),
        user_id=_non_empty(row.get("user_id")),
        company_id=_non_empty(row.get("company_id")),
      ),
    )

  allowed = _parse_allowed_company_ids(row.get("allowed_company_ids"))
  if allowed == "invalid":
    log.error("refusing key with an unreadable company allowlist", apiKeyId=_str(row.get("api_key_id")))
    return ApiKeyError("Invalid API key", 401)

  read_only = _parse_read_only_company_ids(row.get("read_only_company_ids"), allowed)
  if read_only == "invalid":
    log.error("refusing key with an unreadable read-only company list", apiKeyId=_str(row.get("api_key_id")))
    return ApiKeyError("Invalid API key", 401)

  company_id = _str(row.get("company_id"))
  if company_id is None:
    company_id = await _bind_unbound_key(session, row.get("user_id"), row.get("api_key_id"))
  client = _non_empty(row.get("client"))

  return ApiKeyAuth(
    user_id=str(row["user_id"]),
    company_id=company_id,
    api_key_id=_str(row.get("api_key_id")),
    api_key_name=row.get("api_key_name"),
    scopes=validate_scopes(row.get("scopes")) or list(DEFAULT_SCOPES),
    mode="test" if row.get("mode") == "test" else "live",
    unattended_commit_limit=_parse_unattended_commit_limit(row.get("unattended_commit_limit")),
    allowed_company_ids=allowed,
    read_only_company_ids=read_only,
    service_account=_parse_service_account(row.get("service_account_id"), row.get("service_account_name")),
    agent_identity_id=_non_empty(row.get("agent_identity_id")),
    client=client,
    client_name=await registered_client_name(session, client),
  )


async def _bind_unbound_key(session: AsyncSession, user_id: object, api_key_id: object) -> str | None:
  """Late binding for a key minted before the user's first company existed: the first validation after one exists
  binds it (only an unbound row is rewritten). A failed resolution leaves it unbound; the write is best-effort."""
  from api.companies import service as companies_service

  try:
    company_id = await companies_service.get_active_company_id(session, user_id)  # type: ignore[arg-type]
  except Exception:
    return None
  if not company_id:
    return None
  if api_key_id:
    try:
      async with session.begin_nested():
        await session.execute(text("UPDATE api_keys SET company_id = :c WHERE id = :id AND company_id IS NULL"), {"c": company_id, "id": api_key_id})
    except Exception as e:
      log.warning("api key late binding failed", error=repr(e))
  return str(company_id)


class ApiKeyRpcError(Exception):
  """A RAISE of the allowlist RPCs: its message and SQLSTATE."""

  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


def _dedupe(ids: list[UUID] | None) -> list[UUID] | None:
  if ids is None:
    return None
  out: list[UUID] = []
  for i in ids:
    if i is not None and i not in out:
      out.append(i)
  return out or None


async def _not_members(session: AsyncSession, user_id: UUID, company_ids: list[UUID]) -> list[UUID]:
  rows = (
    await session.execute(
      text("""
        SELECT a.cid FROM unnest(CAST(:ids AS uuid[])) AS a(cid)
         WHERE NOT EXISTS (SELECT 1 FROM company_members cm JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
                            WHERE cm.user_id = :u AND cm.company_id = a.cid)
         ORDER BY a.cid
      """),
      {"ids": company_ids, "u": user_id},
    )
  ).scalars()
  return list(rows)


async def create_api_key_with_allowlist(
  session: AsyncSession,
  *,
  user_id: UUID,
  company_id: UUID | None,
  key_hash: str,
  key_prefix: str,
  name: str | None,
  scopes: list[str] | None,
  mode: str | None,
  client: str | None,
  refresh_token_hash: str | None,
  sod_acknowledged_at: Any,
  sod_acknowledged_by: UUID | None,
  unattended_commit_limit: Decimal | None,
  company_ids: list[UUID] | None,
  read_only_company_ids: list[UUID] | None = None,
) -> UUID:
  """Port of the create_api_key_with_allowlist RPC: the key row and its allowlist rows in one transaction, after
  re-checking that every listed company is a live membership, that the default company is in the list, and that the
  read-only companies are inside it."""
  ids = _dedupe(company_ids)
  read_only = sorted(set(_dedupe(read_only_company_ids) or []), key=str) or None
  if read_only is not None:
    if ids is None:
      raise ApiKeyRpcError("create_api_key_with_allowlist: read-only companies require a company allowlist", "23514")
    outside = sorted((r for r in read_only if r not in ids), key=str)
    if outside:
      raise ApiKeyRpcError(f"create_api_key_with_allowlist: read-only companies {outside} are not in the allowlist", "23514")
  if ids is not None:
    not_member = await _not_members(session, user_id, ids)
    if not_member:
      raise ApiKeyRpcError(f"create_api_key_with_allowlist: user {user_id} is not a live member of company {not_member}", "42501")
    if company_id is None or company_id not in ids:
      raise ApiKeyRpcError(f"create_api_key_with_allowlist: default company {company_id} is not in the allowlist", "23514")

  async with session.begin_nested():
    key_id = (
      await session.execute(
        text("""
          INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes, mode, client, refresh_token_hash,
                                sod_acknowledged_at, sod_acknowledged_by, unattended_commit_limit)
          VALUES (:u, :c, :h, :p, COALESCE(:n, 'Unnamed key'), :s, COALESCE(:m, 'live'), :cl, :rt, :sa, :sb, :lim)
          RETURNING id
        """),
        {
          "u": user_id,
          "c": company_id,
          "h": key_hash,
          "p": key_prefix,
          "n": name,
          "s": scopes,
          "m": mode,
          "cl": client,
          "rt": refresh_token_hash,
          "sa": sod_acknowledged_at,
          "sb": sod_acknowledged_by,
          "lim": unattended_commit_limit,
        },
      )
    ).scalar_one()
    for company in ids or []:
      await session.execute(
        text("INSERT INTO api_key_companies (api_key_id, company_id, access) VALUES (:k, :c, :a)"),
        {"k": key_id, "c": company, "a": "read" if read_only and company in read_only else "write"},
      )
  return key_id


async def replace_api_key_allowlist(
  session: AsyncSession, *, api_key_id: UUID, company_ids: list[UUID] | None, read_only_company_ids: list[UUID] | None = None
) -> int:
  """Port of the replace_api_key_allowlist RPC: replace a live key's allowlist as a set. None company_ids makes the
  key unrestricted (refused while it has read-only companies unless read_only_company_ids is an explicit empty list);
  read_only_company_ids None keeps the levels of rows that stay, a list sets every level. Returns the row count."""
  user_id = (
    await session.execute(text("SELECT user_id FROM api_keys WHERE id = :k AND revoked_at IS NULL FOR UPDATE"), {"k": api_key_id})
  ).scalar_one_or_none()
  if user_id is None:
    raise ApiKeyRpcError(f"replace_api_key_allowlist: api key {api_key_id} does not exist or is revoked", "P0002")

  ids = _dedupe(company_ids)
  read_only = sorted(set(_dedupe(read_only_company_ids) or []), key=str) or None

  if ids is None:
    if read_only is not None:
      raise ApiKeyRpcError("replace_api_key_allowlist: read-only companies require a company allowlist", "23514")
    if read_only_company_ids is None:
      has_read = (
        await session.execute(text("SELECT EXISTS (SELECT 1 FROM api_key_companies WHERE api_key_id = :k AND access = 'read')"), {"k": api_key_id})
      ).scalar_one()
      if has_read:
        raise ApiKeyRpcError(
          f"replace_api_key_allowlist: api key {api_key_id} has read-only companies; making it unrestricted grants write access there. Pass an empty p_read_only_company_ids to confirm",  # noqa: E501
          "23514",
        )
    await session.execute(text("DELETE FROM api_key_companies WHERE api_key_id = :k"), {"k": api_key_id})
    return 0

  not_member = await _not_members(session, user_id, ids)
  if not_member:
    raise ApiKeyRpcError(f"replace_api_key_allowlist: user {user_id} is not a live member of company {not_member}", "42501")
  if read_only is not None:
    outside = sorted((r for r in read_only if r not in ids), key=str)
    if outside:
      raise ApiKeyRpcError(f"replace_api_key_allowlist: read-only companies {outside} are not in the allowlist", "23514")

  async with session.begin_nested():
    await session.execute(
      text("DELETE FROM api_key_companies WHERE api_key_id = :k AND company_id <> ALL(CAST(:ids AS uuid[]))"), {"k": api_key_id, "ids": ids}
    )
    for company in ids:
      if read_only_company_ids is None:
        await session.execute(
          text("INSERT INTO api_key_companies (api_key_id, company_id) VALUES (:k, :c) ON CONFLICT (api_key_id, company_id) DO NOTHING"),
          {"k": api_key_id, "c": company},
        )
      else:
        await session.execute(
          text("""
            INSERT INTO api_key_companies (api_key_id, company_id, access) VALUES (:k, :c, :a)
            ON CONFLICT (api_key_id, company_id) DO UPDATE SET access = EXCLUDED.access
          """),
          {"k": api_key_id, "c": company, "a": "read" if read_only and company in read_only else "write"},
        )
  return (await session.execute(text("SELECT count(*) FROM api_key_companies WHERE api_key_id = :k"), {"k": api_key_id})).scalar_one()


async def read_created_key(session: AsyncSession, key_id: UUID, user_id: UUID) -> dict[str, Any] | None:
  """The stored row of a key just created (created_at is the database's), for the create response."""
  row = (
    (
      await session.execute(
        text("SELECT id, key_prefix, name, scopes, mode, created_at FROM api_keys WHERE id = :k AND user_id = :u"), {"k": key_id, "u": user_id}
      )
    )
    .mappings()
    .first()
  )
  return dict(row) if row else None


_KEY_COLUMNS = ", ".join(
  ["id", "key_prefix", "name", "scopes", "mode", "rate_limit_rpm", "unattended_commit_limit", "last_used_at", "revoked_at", "created_at", "client"]
  + ["user_id", "service_account_id", "company_id"]
)


async def list_company_keys(session: AsyncSession, company_id: UUID, *, only_user_id: UUID | None = None) -> list[dict[str, Any]]:
  """The company's keys, live and revoked, newest first (never the key value); with `only_user_id`, that user's keys
  only (api_keys_select: a key is visible to its owner and to the company's owners and admins)."""
  own_only = "" if only_user_id is None else " AND user_id = :u"
  rows = (
    (
      await session.execute(
        text(f"SELECT {_KEY_COLUMNS} FROM api_keys WHERE company_id = :c{own_only} ORDER BY created_at DESC"),
        {"c": company_id, **({} if only_user_id is None else {"u": only_user_id})},
      )
    )
    .mappings()
    .all()
  )
  return [dict(r) for r in rows]


async def list_own_keys(session: AsyncSession, user_id: UUID) -> list[dict[str, Any]]:
  """The user's own keys wherever they are homed, live and revoked, newest first (api_keys_select lets an owner read
  their own rows)."""
  rows = (await session.execute(text(f"SELECT {_KEY_COLUMNS} FROM api_keys WHERE user_id = :u ORDER BY created_at DESC"), {"u": user_id})).mappings().all()
  return [dict(r) for r in rows]
