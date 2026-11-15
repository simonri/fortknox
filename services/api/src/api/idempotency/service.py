"""Idempotency layer for agent-safe retries (port of lib/api/idempotency.ts).

An agent (MCP, automation webhook, scripted client) retries an operation after a network blip. Without idempotency
the retry creates a duplicate side effect: two invoices, two journal entries, two emails.

Contract:
  1. The caller supplies an `idempotency_key` per logical operation.
  2. The server hashes the canonical request body and consults idempotency_keys.
  3. Hit + matching hash: return the cached response (suppress side effects).
  4. Hit + different hash: raise IdempotencyKeyReuseError (409 in HTTP).
  5. Miss: proceed; on success, persist the response.

Keys are scoped per (user, company): the same key across two companies cannot collide, and a multi-company user
replaying a key in the wrong company can never receive the other company's cached response.

The 24-hour TTL is the `expires_at` column plus the cleanup cron (`api.idempotency.jobs`). After 24h the same key
may be reused: agents that retry that long after the original request are not retrying, they're starting over.
"""

import hashlib
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import delete, func, insert, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_string, js_stringify, utf16_sort_key
from api.common.utils import utc_now
from api.logging import Logger
from api.models.platform import IdempotencyKey

log: Logger = structlog.get_logger()

type IdempotencyScope = Literal["mcp_tool", "api_route"]
type IdempotencyStatus = Literal["success", "error"]

UNIQUE_VIOLATION = "23505"


class IdempotencyKeyReuseError(Exception):
  code = "IDEMPOTENCY_KEY_REUSE"

  def __init__(self, key: str) -> None:
    super().__init__(f'Idempotency key "{key}" was previously used with a different request body. Use a fresh key or send the original request.')
    self.key = key


@dataclass(frozen=True, slots=True)
class IdempotencyHit:
  status: IdempotencyStatus
  body: dict[str, Any]


def _canonical_json(value: Any) -> str:
  if isinstance(value, dict):
    keys = sorted(value, key=utf16_sort_key)
    return "{" + ",".join(js_string(k) + ":" + _canonical_json(value[k]) for k in keys) + "}"
  if isinstance(value, list | tuple):
    return "[" + ",".join(_canonical_json(v) for v in value) + "]"
  return js_stringify(value)


def hash_request(body: Any) -> str:
  """Canonical hash of a request body. Keys are sorted recursively so semantically identical bodies hash the same
  regardless of property order."""
  return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


async def check_idempotency_key(session: AsyncSession, user_id: UUID, company_id: UUID, key: str, request_hash: str) -> IdempotencyHit | None:
  """A previously cached response, or None when there is none (the caller proceeds).

  Raises IdempotencyKeyReuseError when the key exists with a different request hash: the caller is misusing it."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          select(IdempotencyKey.request_hash, IdempotencyKey.response_status, IdempotencyKey.response_body, IdempotencyKey.expires_at).where(
            IdempotencyKey.user_id == user_id, IdempotencyKey.company_id == company_id, IdempotencyKey.key == key
          )
        )
      ).one_or_none()
  except DBAPIError:
    # The TS treats a failed lookup as a miss.
    return None
  if row is None:
    return None

  # Expired entries are misses; the cleanup cron deletes them.
  if row.expires_at is not None and row.expires_at < utc_now():
    return None

  if row.request_hash != request_hash:
    raise IdempotencyKeyReuseError(key)

  return IdempotencyHit(status=row.response_status, body=row.response_body or {})


async def store_idempotency_response(
  session: AsyncSession,
  user_id: UUID,
  company_id: UUID,
  key: str,
  request_hash: str,
  status: IdempotencyStatus,
  body: dict[str, Any],
  scope: IdempotencyScope = "mcp_tool",
) -> None:
  """Persist the response for a key. Best effort: a duplicate-row race is swallowed so two concurrent retries don't
  fight over the cache; the first writer wins. Runs in a savepoint, so a refused insert leaves the caller's
  transaction usable."""
  try:
    async with session.begin_nested():
      await session.execute(
        insert(IdempotencyKey).values(
          user_id=user_id,
          company_id=company_id,
          key=key,
          request_hash=request_hash,
          scope=scope,
          response_status=status,
          response_body=body,
        )
      )
  except DBAPIError as e:
    # 23505 is unique_violation: a concurrent retry already inserted, and its cached response is what later reads
    # return. Anything else is logged but does not fail the operation, which already succeeded; failing to persist
    # the cache only weakens future retries.
    if getattr(e.orig, "sqlstate", None) != UNIQUE_VIOLATION and getattr(getattr(e.orig, "__cause__", None), "sqlstate", None) != UNIQUE_VIOLATION:
      log.warning("[idempotency] failed to persist response", error=str(e.orig))


async def cleanup_expired_idempotency_keys(session: AsyncSession) -> int:
  """Sweep expired rows; the number deleted, for logging."""
  try:
    async with session.begin_nested():
      result = await session.execute(delete(IdempotencyKey).where(IdempotencyKey.expires_at < func.now()))
  except DBAPIError as e:
    raise RuntimeError(f"Idempotency cleanup failed: {e.orig}") from e
  return int(result.rowcount or 0)  # type: ignore[attr-defined]


__all__ = [
  "IdempotencyHit",
  "IdempotencyKeyReuseError",
  "IdempotencyScope",
  "check_idempotency_key",
  "cleanup_expired_idempotency_keys",
  "hash_request",
  "store_idempotency_response",
]
