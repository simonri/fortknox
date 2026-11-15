"""Port of src/lib/api/__tests__/token-rate-limit.test.ts (vi.useFakeTimers becomes an injected clock)."""

from datetime import UTC, datetime

from api.common.token_rate_limit import create_token_rate_limiter


class FakeClock:
  def __init__(self, at: str) -> None:
    self.set(at)

  def set(self, at: str) -> None:
    self.ms = datetime.fromisoformat(at).astimezone(UTC).timestamp() * 1000

  def __call__(self) -> float:
    return self.ms


class TestCreateTokenRateLimiter:
  def test_allows_up_to_max_requests_per_window_then_refuses(self) -> None:
    limiter = create_token_rate_limiter(max=3, window_ms=60_000)
    assert limiter.allow("a") is True
    assert limiter.allow("a") is True
    assert limiter.allow("a") is True
    assert limiter.allow("a") is False

  def test_keys_the_budget_per_token(self) -> None:
    limiter = create_token_rate_limiter(max=1, window_ms=60_000)
    assert limiter.allow("a") is True
    assert limiter.allow("b") is True
    assert limiter.allow("a") is False

  def test_resets_the_budget_once_the_window_has_passed(self) -> None:
    clock = FakeClock("2026-01-01T00:00:00+00:00")
    limiter = create_token_rate_limiter(max=1, window_ms=60_000, clock=clock)
    assert limiter.allow("a") is True
    assert limiter.allow("a") is False
    clock.set("2026-01-01T00:01:00.001+00:00")
    assert limiter.allow("a") is True

  def test_keeps_separate_limiters_isolated(self) -> None:
    one = create_token_rate_limiter(max=1, window_ms=60_000)
    two = create_token_rate_limiter(max=1, window_ms=60_000)
    assert one.allow("a") is True
    assert two.allow("a") is True
    assert one.allow("a") is False
