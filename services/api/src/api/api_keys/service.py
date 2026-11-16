"""API keys (port of src/lib/auth/api-keys.ts with the RPCs it and the settings routes call:
validate_and_increment_api_key, create_api_key_with_allowlist and replace_api_key_allowlist, all python_service).

Keys are `gnubok_sk_<base64url of 32 random bytes>` (`gnubok_sk_test_...` for test keys), stored as their SHA-256
hex digest (the hash IS the stored credential and the lookup key: never change the algorithm). The prefixes are wire
identifiers (PLAN 1 decision 2).
"""

import base64
import hashlib
import os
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
  ApiKeyScope,
  find_stage_approve_conflict,
  scope_kind,
)

__all__ = [
  "ALL_SCOPES",
  "API_KEY_SCOPES",
  "DEFAULT_OAUTH_SCOPES",
  "DEFAULT_SCOPES",
  "SCOPE_GROUPS",
  "STAGING_SCOPES",
  "TOOL_COUNT_BY_SCOPE",
  "TOOL_SCOPE_MAP",
  "ApiKeyScope",
  "find_stage_approve_conflict",
  "scope_kind",
]

log = structlog.get_logger("auth/api-keys")

KEY_PREFIX = "gnubok_sk_"
REFRESH_TOKEN_PREFIX = "gnubok_rt_"

# The name of every key the MCP OAuth token route minted: the Hem checklist's "Anslut till Claude" marker, and
# reserved (the manual create route refuses it).
OAUTH_MCP_KEY_NAME = "MCP-klient (OAuth)"

# The RPC's window is a fixed one-minute tumbling window per key row, so 60 is an exact upper bound for Retry-After.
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


def extract_bearer_token(authorization: str | None) -> str | None:
  """The token of an `Authorization: Bearer <token>` header value, else None."""
  if not authorization or not authorization.startswith("Bearer "):
    return None
  return authorization[7:]


def has_scope(key_scopes: list[str], required: str) -> bool:
  return required in key_scopes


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


@dataclass(frozen=True, slots=True)
class ApiKeyError:
  error: str
  status: int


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
  just-rotated previous key inside its grace window); its allowlist; the reachable default company; then the fixed
  one-minute window, counted atomically in Redis (ApiKeyWindow: open, count, or refuse when full), and the row's
  last_used_at and window mirror updated. With Redis down the window falls back to the RPC's row-locked counter.
  None where the RPC returned no row (unknown, revoked, membership gone)."""
  row = (
    await session.execute(
      text("""
        SELECT ak.id, ak.user_id, ak.company_id, ak.name, ak.rate_limit_rpm, ak.scopes, ak.mode, ak.unattended_commit_limit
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
  company_id = row.company_id

  if allowed is not None and (company_id is None or company_id not in allowed):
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

  if company_id is not None:
    member = (
      await session.execute(
        text("""
          SELECT EXISTS (SELECT 1 FROM company_members cm JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
                          WHERE cm.user_id = :u AND cm.company_id = :c)
        """),
        {"u": row.user_id, "c": company_id},
      )
    ).scalar_one()
    if not member:
      return None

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
  }
  count = await api_key_window.hit(str(row.id))
  if count is None:
    # Redis unreachable: the RPC's own window on the row, under the row lock, so the limit still holds.
    window = (
      await session.execute(
        text("""
          SELECT request_count, rate_limit_window_start IS NULL OR rate_limit_window_start < now() - interval '1 minute' AS window_expired
            FROM api_keys WHERE id = :id FOR UPDATE
        """),
        {"id": row.id},
      )
    ).one()
    if window.window_expired:
      count = 1
    elif window.request_count >= row.rate_limit_rpm:
      return {**result, "rate_limited": True}
    else:
      count = window.request_count + 1
  elif count > row.rate_limit_rpm:
    return {**result, "rate_limited": True}

  # The DB update: last_used_at and the row's window mirror (what the RPC wrote, and what the settings list reads).
  if count == 1:
    await session.execute(text("UPDATE api_keys SET request_count = 1, rate_limit_window_start = now(), last_used_at = now() WHERE id = :id"), {"id": row.id})
  else:
    await session.execute(text("UPDATE api_keys SET request_count = request_count + 1, last_used_at = now() WHERE id = :id"), {"id": row.id})
  return result


class ApiKeyWindow:
  """The per-key fixed one-minute window in Redis (PLAN 4.4: validate_and_increment_api_key ported to Redis plus a
  DB update). A window opens with the first request and lasts 60 s, as the RPC's rate_limit_window_start did; `hit`
  counts the request atomically and returns the count inside the window, or None when Redis cannot be reached."""

  WINDOW_MS = 60_000
  # INCR, and open the window's expiry on the first hit, in one atomic step.
  SCRIPT = "local c = redis.call('INCR', KEYS[1]) if c == 1 then redis.call('PEXPIRE', KEYS[1], ARGV[1]) end return c"

  @staticmethod
  def key(api_key_id: str) -> str:
    return f"api_keys:window:{api_key_id}"

  async def hit(self, api_key_id: str) -> int | None:
    from api.redis import create_redis

    try:
      redis = create_redis("app")
      try:
        return int(await redis.eval(self.SCRIPT, 1, self.key(api_key_id), self.WINDOW_MS))
      finally:
        await redis.aclose()
    except Exception as e:
      log.warning("api key window unavailable; counting on the row", apiKeyId=api_key_id, error=repr(e))
      return None


api_key_window = ApiKeyWindow()


def _str(value: object) -> str | None:
  return None if value is None else str(value)


async def validate_api_key(session: AsyncSession, key: str) -> ApiKeyAuth | ApiKeyError:
  """Validate an API key and count it against its rate limit (one atomic row-locked step). A key without scopes gets
  DEFAULT_SCOPES (read-only)."""
  if is_refresh_token(key):
    return ApiKeyError("Refresh token cannot be used as access token; exchange it at /api/mcp-oauth/token", 401)
  if not key.startswith(KEY_PREFIX):
    return ApiKeyError("Invalid API key format", 401)

  try:
    # A savepoint, so a failed lookup leaves the caller's transaction usable.
    async with session.begin_nested():
      row = await validate_and_increment_api_key(session, hash_api_key(key))
  except Exception as e:
    log.warning("validate_and_increment_api_key failed", error=repr(e))
    row = None
  if not row:
    return ApiKeyError("Invalid API key", 401)

  if row.get("rate_limited"):
    return ApiKeyError("Rate limit exceeded", 429)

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


async def list_company_keys(session: AsyncSession, company_id: UUID, *, only_user_id: UUID | None = None) -> list[dict[str, Any]]:
  """The company's keys, live and revoked, newest first (never the key value); with `only_user_id`, that user's keys
  only (api_keys_select: a key is visible to its owner and to the company's owners and admins)."""
  own_only = "" if only_user_id is None else " AND user_id = :u"
  rows = (
    (
      await session.execute(
        text(f"""
        SELECT id, key_prefix, name, scopes, mode, rate_limit_rpm, unattended_commit_limit, last_used_at, revoked_at,
               created_at, client, user_id
          FROM api_keys WHERE company_id = :c{own_only} ORDER BY created_at DESC
      """),
        {"c": company_id, **({} if only_user_id is None else {"u": only_user_id})},
      )
    )
    .mappings()
    .all()
  )
  return [dict(r) for r in rows]
