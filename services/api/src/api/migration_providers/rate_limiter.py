"""The provider call limiter, one window per provider connection (port of src/lib/providers/rate-limiter.ts, ported early
by import_export.api.03).

Distributed over the Redis the HTTP limiter uses (api.auth.rate_limit_http, which holds Upstash's sliding window), with an
in-memory token bucket per connection when no Redis is configured (local dev).
"""

import asyncio
import hashlib
import time
from dataclasses import dataclass, field

from api.auth import rate_limit_http
from api.auth.rate_limit_http import LimitOutcome, SlidingWindowLimiter
from api.common.execution_budget import (
  check_execution_budget,
  current_execution_budget,
  query_in_execution_budget,
  wait_for_execution_turn,
  wait_in_execution_budget,
)

_FAIL_OPEN_SECONDS = 5.0
"""Upstash's default `timeout`: outside an execution budget a Redis that does not answer lets the call through."""
_LOCAL_BUCKET_IDLE_MS = 60_000
"""A bucket idle this long has refilled and has no waiters, so dropping it is the same as keeping it. Bounds the map in a
long-lived process where tokens rotate into new keys."""
_LOCAL_BUCKET_PRUNE_AT = 100


def connection_rate_key(credential: str) -> str:
  """The window key of one provider connection: a digest of the credential that identifies the connection at the provider
  (its access token, or Björn Lundén's per-company user key, since BL's token is shared by every company). A rotated token
  starts a fresh window; the raw credential never reaches Redis."""
  return hashlib.sha256(credential.encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class RateLimitConfig:
  max_requests: int
  window_ms: int


def _now_ms() -> float:
  return time.time() * 1000


@dataclass(slots=True)
class _LocalBucket:
  tokens: int
  last_refill: float
  last_used: float
  turn: asyncio.Lock = field(default_factory=asyncio.Lock)
  """Waiters are served in arrival order: callers rely on "started first, requested first" (hydrate_invoices serves open
  invoices before paid ones)."""


class TokenBucketRateLimiter:
  def __init__(self, config: RateLimitConfig, prefix: str | None = None) -> None:
    self._config = config
    self._prefix = prefix or "ratelimit"
    self._refill_rate_ms = config.window_ms / config.max_requests
    self._local_buckets: dict[str, _LocalBucket] = {}

  async def acquire(self, connection_key: str) -> None:
    """Wait for a permit in the window of one connection (connection_rate_key)."""
    check_execution_budget()
    redis = rate_limit_http.get_redis()
    if redis is None:
      await self._acquire_local(connection_key)
      return
    limiter = SlidingWindowLimiter(redis, prefix=self._prefix, max_requests=self._config.max_requests, window_ms=self._config.window_ms)
    while True:
      check_execution_budget()
      outcome = await self._limit(limiter, connection_key)
      check_execution_budget()
      if outcome is None or outcome.success:
        return
      await wait_in_execution_budget(max(1, outcome.reset - _now_ms()))

  @staticmethod
  async def _limit(limiter: SlidingWindowLimiter, connection_key: str) -> LimitOutcome | None:
    """One answer of the window, None when an unbounded call gave up on Redis. A bounded invocation never fails open: its
    request is cancelled at the deadline instead."""
    if current_execution_budget() is not None:
      return await query_in_execution_budget(limiter.limit(connection_key))
    try:
      async with asyncio.timeout(_FAIL_OPEN_SECONDS):
        return await limiter.limit(connection_key)
    except TimeoutError:
      return None

  def _local_bucket(self, connection_key: str) -> _LocalBucket:
    existing = self._local_buckets.get(connection_key)
    if existing is not None:
      return existing
    now = _now_ms()
    if len(self._local_buckets) >= _LOCAL_BUCKET_PRUNE_AT:
      self._local_buckets = {key: b for key, b in self._local_buckets.items() if now - b.last_used <= _LOCAL_BUCKET_IDLE_MS}
    bucket = self._local_buckets[connection_key] = _LocalBucket(tokens=self._config.max_requests, last_refill=now, last_used=now)
    return bucket

  def _refill(self, bucket: _LocalBucket) -> None:
    now = _now_ms()
    new_tokens = int((now - bucket.last_refill) // self._refill_rate_ms)
    if new_tokens > 0:
      bucket.tokens = min(self._config.max_requests, bucket.tokens + new_tokens)
      bucket.last_refill = now

  async def _acquire_local(self, connection_key: str) -> None:
    bucket = self._local_bucket(connection_key)
    bucket.last_used = _now_ms()
    await wait_for_execution_turn(self._acquire_in_order(bucket))

  async def _acquire_in_order(self, bucket: _LocalBucket) -> None:
    async with bucket.turn:
      check_execution_budget()
      bucket.last_used = _now_ms()
      self._refill(bucket)
      if bucket.tokens > 0:
        bucket.tokens -= 1
        return
      await wait_in_execution_budget(max(0, self._refill_rate_ms - (_now_ms() - bucket.last_refill)))
      self._refill(bucket)
      bucket.last_used = _now_ms()
      if bucket.tokens > 0:
        bucket.tokens -= 1
