"""Provider migration services. Stubs for the parts other modules need before import_export is ported (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class RetryOptions:
  max_attempts: int | None = None
  initial_delay_ms: int | None = None
  max_delay_ms: int | None = None
  backoff_multiplier: float | None = None
  should_retry: Callable[[Exception, int], bool] | None = None
  get_delay_ms: Callable[[Exception, int], int | None] | None = None


async def with_retry[T](fn: Callable[[], Awaitable[T]], options: RetryOptions | None = None) -> T:
  """Retry `fn` with exponential backoff, each delay through the execution budget."""
  raise PortStub("src/lib/providers/retry.ts:withRetry")


@dataclass(frozen=True, slots=True)
class RateLimitConfig:
  max_requests: int
  window_ms: int


class TokenBucketRateLimiter:
  """Token bucket per provider (Redis-backed, in-memory fallback); `acquire()` waits for a token."""

  def __init__(self, config: RateLimitConfig, prefix: str | None = None) -> None:
    raise PortStub("src/lib/providers/rate-limiter.ts:TokenBucketRateLimiter")

  async def acquire(self) -> None:
    raise PortStub("src/lib/providers/rate-limiter.ts:TokenBucketRateLimiter.acquire")


class FortnoxClient:
  """The Fortnox API client (rate limited, retried, every request inside the execution budget)."""

  def __init__(self) -> None:
    raise PortStub("src/lib/providers/fortnox/client.ts:FortnoxClient")

  async def get(self, access_token: str, path: str) -> Any:
    raise PortStub("src/lib/providers/fortnox/client.ts:FortnoxClient.get")
