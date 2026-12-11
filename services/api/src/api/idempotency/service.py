"""Idempotency layer for agent-safe retries (port of lib/api/idempotency.ts).

An agent (MCP, automation webhook, scripted client) retries an operation after a network blip. Without idempotency
the retry creates a duplicate side effect: two invoices, two journal entries, two emails.

Contract:
  1. The caller supplies an `idempotency_key` per logical operation.
  2. Before the write runs, the server claims the key with a hash of the canonical request (claim_idempotency_key,
     the port of the claim_idempotency_key RPC: one locked decision).
  3. A finished first call with the same hash: its stored response is returned and nothing runs.
  4. A live row with a different hash: IdempotencyKeyReuseError (409).
  5. The same hash while the first call still runs: IdempotencyKeyInProgressError (409, retry after a moment).
     Without the claim both overlapping calls ran, which in a ledger is a second verifikat; a stateless MCP client
     resends on any broken stream, so overlapping repeats are ordinary.
  6. Otherwise the caller holds the claim and runs the write: on success claim.complete() stores the response, on a
     failure claim.release() gives the key back so a retry runs again (failures are never stored).

A claim that is neither completed nor released (its request was killed) is taken over by the next request with the
key once it is older than IDEMPOTENCY_CLAIM_TTL_SECONDS. If a claim cannot be made at all, the key is looked up and
the response stored after the write, as before claims existed (_lookup_without_claim).

The claim runs in the caller's transaction, where Accounted's RPC committed on its own: the advisory lock it takes
holds until the request commits, so an overlapping repeat waits for the first call and then replays its answer
(docs/port/DECISIONS.md).

Keys are scoped per (user, company): the same key across two companies cannot collide, and a multi-company user
replaying a key in the wrong company can never receive the other company's cached response. A company create, which
has no company until it runs, is keyed per (user, scope) instead. The table's policy was per user
(idempotency_keys_select_own), so the claim's statements run unscoped and filter by user: a company-create row has
no company, or the company the write created, which the CompanyScoped hook of the caller's request would hide.

The 24-hour TTL is the `expires_at` column plus the cleanup cron (`api.idempotency.jobs`). After 24h the same key
may be reused: agents that retry that long after the original request are not retrying, they're starting over.
"""

import hashlib
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal, Protocol
from uuid import UUID

import structlog
from sqlalchemy import bindparam, delete, func, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_string, js_stringify, utf16_sort_key
from api.common.utils import utc_now
from api.companies.scoping import unscoped
from api.logging import Logger
from api.models.platform import IdempotencyKey

log: Logger = structlog.get_logger()

# `company_create` marks a write that has no company until it runs (creating one): its key is claimed per
# (user, scope) and the row is stored under the company the write created, see IdempotencyClaimTarget.company_id.
type IdempotencyScope = Literal["mcp_tool", "api_route", "company_create"]
type IdempotencyStatus = Literal["success", "error"]

UNIQUE_VIOLATION = "23505"

# How long a claim holds its key before another request may take it over. It must outlast the longest request that
# can hold one, or a slow first call would be overtaken while it still runs: Accounted served MCP with a maxDuration
# of 800 s and its v1 routes stopped at 300 s, so a claim older than that belonged to a request that could no longer
# finish. 900 s is 800 s plus a margin.
IDEMPOTENCY_CLAIM_TTL_SECONDS = 900

# Retry-After for a key whose first call is still running. Most writes finish within a second or two, after which
# the same request replays their answer.
IDEMPOTENCY_IN_PROGRESS_RETRY_AFTER_SECONDS = 2

# How long a stored response replays: 24 h, the table's default for an inserted row.
_RESPONSE_TTL = timedelta(hours=24)

# The reason the claim's statements run unscoped: each filters by user, as the table's policy did, and must see a
# company-create row whatever company the request is scoped to.
_PER_USER = "idempotency keys are per user (idempotency_keys_select_own)"


class IdempotencyKeyReuseError(Exception):
  code = "IDEMPOTENCY_KEY_REUSE"

  def __init__(self, key: str) -> None:
    super().__init__(f'Idempotency key "{key}" was previously used with a different request body. Use a fresh key or send the original request.')
    self.key = key


class IdempotencyKeyInProgressError(Exception):
  """The same key and request while the first call with them still runs."""

  code = "IDEMPOTENCY_KEY_IN_PROGRESS"
  retry_after_seconds = IDEMPOTENCY_IN_PROGRESS_RETRY_AFTER_SECONDS

  def __init__(self, key: str) -> None:
    super().__init__(
      f'A request with idempotency key "{key}" and the same payload is still running. '
      + f"Retry the same request in {IDEMPOTENCY_IN_PROGRESS_RETRY_AFTER_SECONDS} s with the same key: "
      + "once the first one has finished, the retry returns its answer without writing again."
    )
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


@dataclass(frozen=True, slots=True)
class IdempotencyClaimTarget:
  """Who claims a key, for which write. `company_id` is None only for scope 'company_create': a company create has
  no company until it runs, so its key is claimed per (user, scope) and complete() names the company it created."""

  user_id: UUID
  company_id: UUID | None
  scope: IdempotencyScope
  key: str
  request_hash: str


class IdempotencyClaim(Protocol):
  """A key this request holds: settle it exactly once, after the write ran."""

  async def complete(self, status: IdempotencyStatus, body: dict[str, Any], *, company_id: UUID | None = None) -> None:
    """Store the response under the key: a repeat with the same request replays it for 24 h. `company_id` is the
    company a company_create claim created. Best effort and never raises: the write already happened, and a failed
    store only means a later repeat waits for the claim TTL and runs again."""
    ...

  async def release(self) -> None:
    """Give the key back after a failure (an exception, a 5xx): a retry with the same key runs again. Never raises;
    a claim it cannot delete frees itself at the claim TTL."""
    ...


@dataclass(frozen=True, slots=True)
class IdempotencyClaimResult:
  """One of the two: a stored response to return without running anything, or the claim to settle."""

  replay: IdempotencyHit | None = None
  claim: IdempotencyClaim | None = None


async def claim_idempotency_key(session: AsyncSession, target: IdempotencyClaimTarget) -> IdempotencyClaimResult:
  """Claim `target.key` before running the write it guards. One locked decision:

  - a finished first call with the same request hash: `replay`, run nothing;
  - a live row with another hash: IdempotencyKeyReuseError;
  - the same hash while the first call still runs: IdempotencyKeyInProgressError;
  - no live row (none, or one past its TTL: an abandoned claim, a response older than 24 h): `claim`, run the write,
    then complete or release.

  When the claim cannot be made (its statements fail, or answer nothing usable) this degrades to what every keyed
  write did before claims existed: look the key up, and store the response after the write (_lookup_without_claim).
  That keeps every sequential retry safe; only the overlap guard is lost for as long as the claim is unavailable, and
  it is logged as an alert."""
  try:
    answer = await _claim_in_database(session, target)
  except Exception as e:
    log.warning(
      "idempotency claim unavailable; looking the key up without a claim",
      alert=True,
      scope=target.scope,
      code=getattr(getattr(e, "orig", None), "sqlstate", None) or getattr(e, "code", None),
    )
    return await _lookup_without_claim(session, target)

  outcome = answer.get("outcome") if isinstance(answer, dict) else None
  if isinstance(answer, dict):
    if outcome == "replay":
      body = answer.get("response_body")
      return IdempotencyClaimResult(replay=IdempotencyHit(status="error" if answer.get("response_status") == "error" else "success", body=body or {}))
    if outcome == "reuse":
      raise IdempotencyKeyReuseError(target.key)
    if outcome == "in_progress":
      raise IdempotencyKeyInProgressError(target.key)
    claim_id = answer.get("claim_id")
    if outcome == "claimed" and isinstance(claim_id, str):
      return IdempotencyClaimResult(claim=_HeldClaim(session, UUID(claim_id)))
  log.warning("idempotency claim answered nothing usable; looking the key up without a claim", alert=True, scope=target.scope)
  return await _lookup_without_claim(session, target)


async def _claim_in_database(session: AsyncSession, target: IdempotencyClaimTarget) -> dict[str, Any] | None:
  """The claim_idempotency_key RPC (python_service): its outcome, shaped as the function's jsonb answer."""
  if not target.user_id or not target.scope or target.request_hash is None or not (target.key or "").strip(" "):
    raise ValueError("claim_idempotency_key: user, scope, key and request hash are required")
  # Tenancy: a key is scoped to (user, company). Only a company create, which has no company yet, is claimed per
  # (user, scope).
  if target.company_id is None and target.scope != "company_create":
    raise ValueError(f"claim_idempotency_key: scope {target.scope} needs a company")

  # The RPC ran in a transaction of its own, so its now() was the call's time; the caller's transaction began earlier.
  now = func.clock_timestamp()
  async with unscoped(reason=_PER_USER), session.begin_nested():
    # One claim decision at a time per key: a concurrent call with the same key waits here until this transaction
    # ends, and its next statement then sees the row this one wrote. Released at commit or rollback.
    lock_key = f"idempotency_keys:{target.user_id}:{target.company_id if target.company_id is not None else target.scope}:{target.key}"
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))").bindparams(bindparam("k", lock_key)))

    live = select(IdempotencyKey.request_hash, IdempotencyKey.state, IdempotencyKey.response_status, IdempotencyKey.response_body).where(
      IdempotencyKey.user_id == target.user_id, IdempotencyKey.key == target.key, IdempotencyKey.expires_at > now
    )
    if target.company_id is not None:
      live = live.where(IdempotencyKey.company_id == target.company_id)
    else:
      live = live.where(IdempotencyKey.scope == target.scope).order_by(IdempotencyKey.created_at.desc()).limit(1)
    row = (await session.execute(live)).one_or_none()

    if row is not None:
      if row.request_hash != target.request_hash:
        return {"outcome": "reuse"}
      if row.state == "completed":
        return {"outcome": "replay", "response_status": row.response_status, "response_body": row.response_body}
      return {"outcome": "in_progress"}

    # No live row: take the key. A dead row for it (a claim past its TTL, a response past its 24 h) gives way.
    dead = delete(IdempotencyKey).where(IdempotencyKey.user_id == target.user_id, IdempotencyKey.key == target.key, IdempotencyKey.expires_at <= now)
    if target.company_id is not None:
      dead = dead.where(IdempotencyKey.company_id == target.company_id)
    else:
      dead = dead.where(IdempotencyKey.scope == target.scope, IdempotencyKey.company_id.is_(None))
    await session.execute(dead)

    claim_id = (
      await session.execute(
        insert(IdempotencyKey)
        .values(
          user_id=target.user_id,
          company_id=target.company_id,
          key=target.key,
          request_hash=target.request_hash,
          scope=target.scope,
          state="in_progress",
          expires_at=now + func.make_interval(0, 0, 0, 0, 0, 0, IDEMPOTENCY_CLAIM_TTL_SECONDS),
        )
        .returning(IdempotencyKey.id)
      )
    ).scalar_one()
  return {"outcome": "claimed", "claim_id": str(claim_id)}


class _UnclaimedKey:
  """The key handled as before claims existed: the response inserted after the write. Overlapping requests with the
  key can both run here, which is why it is only the fallback for an unavailable claim."""

  def __init__(self, session: AsyncSession, target: IdempotencyClaimTarget) -> None:
    self._session = session
    self._target = target

  async def complete(self, status: IdempotencyStatus, body: dict[str, Any], *, company_id: UUID | None = None) -> None:
    target = self._target
    company = company_id if company_id is not None else target.company_id
    if company is None:
      return
    try:
      await store_idempotency_response(self._session, target.user_id, company, target.key, target.request_hash, status, body, target.scope)
    except Exception as e:
      log.warning("failed to store the response of an unclaimed key", error=repr(e))

  async def release(self) -> None:
    # Nothing was claimed, so there is nothing to give back.
    return None


async def _lookup_without_claim(session: AsyncSession, target: IdempotencyClaimTarget) -> IdempotencyClaimResult:
  if target.company_id is None:
    hit = await check_user_scoped_idempotency_key(session, target.user_id, target.scope, target.key, target.request_hash)
  else:
    hit = await check_idempotency_key(session, target.user_id, target.company_id, target.key, target.request_hash)
  if hit is not None:
    return IdempotencyClaimResult(replay=hit)
  return IdempotencyClaimResult(claim=_UnclaimedKey(session, target))


class _HeldClaim:
  """Both settle only a row still in progress under this claim's id: a claim overtaken after the TTL was deleted by
  the request that took the key, so nothing here can overwrite that request's row."""

  def __init__(self, session: AsyncSession, claim_id: UUID) -> None:
    self._session = session
    self._claim_id = claim_id

  async def complete(self, status: IdempotencyStatus, body: dict[str, Any], *, company_id: UUID | None = None) -> None:
    values: dict[str, Any] = {"state": "completed", "response_status": status, "response_body": body, "expires_at": utc_now() + _RESPONSE_TTL}
    if company_id is not None:
      values["company_id"] = company_id
    try:
      async with unscoped(reason=_PER_USER), self._session.begin_nested():
        await self._session.execute(update(IdempotencyKey).where(IdempotencyKey.id == self._claim_id, IdempotencyKey.state == "in_progress").values(**values))
    except Exception as e:
      log.warning("failed to store the response of a claimed key", claimId=str(self._claim_id), error=repr(e))

  async def release(self) -> None:
    try:
      async with unscoped(reason=_PER_USER), self._session.begin_nested():
        await self._session.execute(delete(IdempotencyKey).where(IdempotencyKey.id == self._claim_id, IdempotencyKey.state == "in_progress"))
    except Exception as e:
      log.warning("failed to release a claimed key", claimId=str(self._claim_id), error=repr(e))


async def check_idempotency_key(session: AsyncSession, user_id: UUID, company_id: UUID, key: str, request_hash: str) -> IdempotencyHit | None:
  """Look up a key without claiming it: for a call that writes nothing (a v1 dry run), for MCP staging, which still
  stores after the fact (store_idempotency_response), and when a claim cannot be made (_lookup_without_claim).

  None when no live entry exists (the caller proceeds); the cached response when the key and hash match. Raises
  IdempotencyKeyReuseError when the key exists with a different request hash (the caller is misusing it), and
  IdempotencyKeyInProgressError for a claim with the same hash: that request is still running and has no response to
  replay yet."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          select(
            IdempotencyKey.request_hash, IdempotencyKey.response_status, IdempotencyKey.response_body, IdempotencyKey.expires_at, IdempotencyKey.state
          ).where(IdempotencyKey.user_id == user_id, IdempotencyKey.company_id == company_id, IdempotencyKey.key == key)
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

  if row.state == "in_progress":
    raise IdempotencyKeyInProgressError(key)

  return IdempotencyHit(status=row.response_status, body=row.response_body or {})


async def check_user_scoped_idempotency_key(
  session: AsyncSession, user_id: UUID, scope: IdempotencyScope, key: str, request_hash: str
) -> IdempotencyHit | None:
  """Look up a key for a write that has no company before it runs: creating a company (POST /api/v1/companies,
  gnubok_create_company). A completed row is stored under the company the write created, so the lookup is per
  (user, scope, key). A key a user once spent on a company-scoped write never matches here: the scope differs. Used
  when a company-create claim cannot be made (_lookup_without_claim).

  Same contract as check_idempotency_key: None on a miss (or an expired row), the cached response on a match,
  IdempotencyKeyReuseError for a different hash, IdempotencyKeyInProgressError for a claim with the same hash."""
  try:
    async with unscoped(reason=_PER_USER), session.begin_nested():
      row = (
        await session.execute(
          select(IdempotencyKey.request_hash, IdempotencyKey.response_status, IdempotencyKey.response_body, IdempotencyKey.state)
          .where(IdempotencyKey.user_id == user_id, IdempotencyKey.scope == scope, IdempotencyKey.key == key, IdempotencyKey.expires_at > utc_now())
          .order_by(IdempotencyKey.created_at.desc())
          .limit(1)
        )
      ).one_or_none()
  except DBAPIError:
    # A failed lookup is a miss, as in check_idempotency_key.
    return None
  if row is None:
    return None

  if row.request_hash != request_hash:
    raise IdempotencyKeyReuseError(key)

  if row.state == "in_progress":
    raise IdempotencyKeyInProgressError(key)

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
  """Persist the response for a key after the write, without a claim. Left for MCP staging, where an overlapping
  repeat stages a second pending operation that still needs its own approval, and for a write whose claim could not
  be made (_lookup_without_claim); every other direct write claims first (claim_idempotency_key).

  Best effort: a duplicate-row race is swallowed so two concurrent retries don't fight over the cache; the first
  writer wins. Runs in a savepoint, so a refused insert leaves the caller's transaction usable."""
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
  "IDEMPOTENCY_CLAIM_TTL_SECONDS",
  "IDEMPOTENCY_IN_PROGRESS_RETRY_AFTER_SECONDS",
  "IdempotencyClaim",
  "IdempotencyClaimResult",
  "IdempotencyClaimTarget",
  "IdempotencyHit",
  "IdempotencyKeyInProgressError",
  "IdempotencyKeyReuseError",
  "IdempotencyScope",
  "check_idempotency_key",
  "check_user_scoped_idempotency_key",
  "claim_idempotency_key",
  "cleanup_expired_idempotency_keys",
  "hash_request",
  "store_idempotency_response",
]
