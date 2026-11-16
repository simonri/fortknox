"""HTTP rate limit check (port of src/lib/auth/rate-limit-http.ts, ported early by auth.api.01 from auth.api.02).

Accounted used Upstash Ratelimit's sliding window over Upstash's REST Redis. Fortknox runs its own Redis (the one
platform's api.rate_limit middleware uses), so the limiter is the same sliding-window algorithm as one Lua script on
that Redis: the current fixed window's count plus the previous window's count weighted by how much of it still
overlaps, refused at `max_requests`. Keys are `<prefix>:<identifier>:<window index>`, as Upstash's were.

Fail-open is deliberate for local dev and self-hosted installs (no Redis required). On a hosted production
deployment a missing Redis is a misconfiguration: it is reported once per process at error level with the alert
flag, and the request is still allowed. Upstash's three credential pairs collapse into one setting
(FORTKNOX_REDIS_HOST), so "configured" means that setting is present.
"""

import math
import time
from dataclasses import dataclass

import structlog
from starlette.responses import JSONResponse

from api.redis import Redis, create_redis

log = structlog.get_logger("auth.rate-limit")

TOO_MANY_REQUESTS = "För många förfrågningar. Försök igen om en stund."

# Upstash's slidingWindow script: refuse (-1) when the weighted count is full, else count the request.
_SLIDING_WINDOW = """
local current_key = KEYS[1]
local previous_key = KEYS[2]
local tokens = tonumber(ARGV[1])
local now = tonumber(ARGV[2])
local window = tonumber(ARGV[3])
local in_current = tonumber(redis.call("GET", current_key) or "0")
local in_previous = tonumber(redis.call("GET", previous_key) or "0")
local percentage_in_current = (now % window) / window
in_previous = math.floor((1 - percentage_in_current) * in_previous)
if in_previous + in_current >= tokens then
  return -1
end
local new_value = redis.call("INCRBY", current_key, 1)
if new_value == 1 then
  redis.call("PEXPIRE", current_key, window * 2 + 1000)
end
return tokens - (new_value + in_previous)
"""


@dataclass(frozen=True, slots=True)
class LimitOutcome:
  success: bool
  limit: int
  remaining: int
  reset: int  # epoch ms when the current window ends


class SlidingWindowLimiter:
  def __init__(self, redis: Redis, *, prefix: str, max_requests: int, window_ms: int) -> None:
    self.redis = redis
    self.prefix = prefix
    self.max_requests = max_requests
    self.window_ms = window_ms

  async def limit(self, identifier: str) -> LimitOutcome:
    now = int(time.time() * 1000)
    current = now // self.window_ms
    keys = [f"{self.prefix}:{identifier}:{current}", f"{self.prefix}:{identifier}:{current - 1}"]
    remaining = int(await self.redis.eval(_SLIDING_WINDOW, 2, *keys, self.max_requests, now, self.window_ms))
    reset = (current + 1) * self.window_ms
    return LimitOutcome(success=remaining >= 0, limit=self.max_requests, remaining=max(0, remaining), reset=reset)


_redis: Redis | None = None
_limiters: dict[str, SlidingWindowLimiter] = {}
_reported_not_configured = False


def is_rate_limiter_configured() -> bool:
  """Whether the Redis the limiter needs is configured (health surfaces report it)."""
  from api.settings import settings

  return bool(settings.REDIS_HOST)


def get_redis() -> Redis | None:
  """The shared limiter Redis client, or None without configuration."""
  global _redis
  if _redis is not None:
    return _redis
  if not is_rate_limiter_configured():
    return None
  _redis = create_redis("rate-limit")
  return _redis


def _get_limiter(prefix: str, max_requests: int, window_ms: int) -> SlidingWindowLimiter | None:
  key = f"{prefix}:{max_requests}:{window_ms}"
  cached = _limiters.get(key)
  if cached is not None:
    return cached
  client = get_redis()
  if client is None:
    return None
  limiter = SlidingWindowLimiter(client, prefix=prefix, max_requests=max_requests, window_ms=window_ms)
  _limiters[key] = limiter
  return limiter


def _report_not_configured_once() -> None:
  global _reported_not_configured
  if _reported_not_configured:
    return
  _reported_not_configured = True
  from api.settings import Environment, settings

  if settings.is_self_hosted():
    return
  if settings.ENV != Environment.production:
    return
  log.error(
    "HTTP rate limiting is disabled: no Redis (FORTKNOX_REDIS_HOST) is configured on a hosted deployment; check_rate_limit() is failing open",
    alert=True,
    operation="rate-limit.not-configured",
  )


def reset_for_tests() -> None:
  """Forget the cached client, limiters and the once-per-process report (Accounted's tests reloaded the module)."""
  global _redis, _reported_not_configured
  _redis = None
  _limiters.clear()
  _reported_not_configured = False


@dataclass(frozen=True, slots=True)
class RateLimitResult:
  ok: bool
  response: JSONResponse | None = None


async def check_rate_limit(*, prefix: str, identifier: str, max_requests: int, window_ms: int) -> RateLimitResult:
  """Sliding-window check: ok, or not ok with a Swedish 429 carrying Retry-After and the X-RateLimit headers.
  Allows the request when no Redis is configured."""
  limiter = _get_limiter(prefix, max_requests, window_ms)
  if limiter is None:
    _report_not_configured_once()
    return RateLimitResult(ok=True)

  outcome = await limiter.limit(identifier)
  if outcome.success:
    return RateLimitResult(ok=True)

  retry_after_sec = max(1, math.ceil((outcome.reset - time.time() * 1000) / 1000))
  response = JSONResponse({"error": TOO_MANY_REQUESTS}, status_code=429)
  response.headers["Retry-After"] = str(retry_after_sec)
  response.headers["X-RateLimit-Limit"] = str(outcome.limit)
  response.headers["X-RateLimit-Remaining"] = str(outcome.remaining)
  response.headers["X-RateLimit-Reset"] = str(math.ceil(outcome.reset / 1000))
  return RateLimitResult(ok=False, response=response)
