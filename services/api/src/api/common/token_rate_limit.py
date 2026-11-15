"""In-memory per-token rate limiter for the public token-authenticated routes (calendar feed, payslip PDF); port of
src/lib/api/token-rate-limit.ts, ported early by platform.api.01.

The token IS the authentication on those routes, so the limit is keyed by token, not by user. Process-local by
design: a multi-worker deploy limits per worker, which is acceptable for these low-value endpoints. Each route
creates its own limiter so the maps stay isolated.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass


def _now_ms() -> float:
  return time.time() * 1000


@dataclass(slots=True)
class _Entry:
  count: int
  reset_at: float


class TokenRateLimiter:
  def __init__(self, *, max: int, window_ms: float, cleanup_every_ms: float = 5 * 60_000, clock: Callable[[], float] = _now_ms) -> None:  # noqa: A002 - the TS option name
    self._max = max
    self._window_ms = window_ms
    self._cleanup_every_ms = cleanup_every_ms
    self._clock = clock
    self._entries: dict[str, _Entry] = {}
    self._last_cleanup = clock()

  def _cleanup(self) -> None:
    """Periodic sweep of expired entries so the map cannot grow without bound."""
    now = self._clock()
    if now - self._last_cleanup < self._cleanup_every_ms:
      return
    self._last_cleanup = now
    for key in [k for k, v in self._entries.items() if now > v.reset_at]:
      del self._entries[key]

  def allow(self, token: str) -> bool:
    """Count one request for `token`; False when the window's budget is spent."""
    self._cleanup()
    now = self._clock()
    entry = self._entries.get(token)
    if entry and now < entry.reset_at:
      if entry.count >= self._max:
        return False
      entry.count += 1
    else:
      self._entries[token] = _Entry(count=1, reset_at=now + self._window_ms)
    return True


def create_token_rate_limiter(*, max: int, window_ms: float, cleanup_every_ms: float = 5 * 60_000, clock: Callable[[], float] = _now_ms) -> TokenRateLimiter:  # noqa: A002
  return TokenRateLimiter(max=max, window_ms=window_ms, cleanup_every_ms=cleanup_every_ms, clock=clock)
