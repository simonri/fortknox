"""Ports of src/lib/providers/__tests__/{provider-text,rate-limiter,rate-limiter-budget,rate-limiter-credentials}.test.ts and
fortnox/__tests__/client.test.ts, with the retry policy that has no TS suite of its own.

The TS chose between Upstash's three REST credential pairs; Fortknox has one Redis setting, so those cases collapse into
"Redis when it is configured". The distributed window runs against the real Redis."""

import asyncio
import copy
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
from api.auth import rate_limit_http
from api.auth.rate_limit_http import LimitOutcome, SlidingWindowLimiter
from api.common import fetch as fetch_module
from api.common.execution_budget import ExecutionBudgetExceeded, with_execution_deadline
from api.migration_providers import provider_retry, rate_limiter
from api.migration_providers.fortnox_client import FortnoxClient
from api.migration_providers.provider_errors import FortnoxApiError
from api.migration_providers.provider_retry import RetryOptions, with_retry
from api.migration_providers.provider_text import clean_provider_payload, clean_provider_text
from api.migration_providers.rate_limiter import RateLimitConfig, TokenBucketRateLimiter, connection_rate_key


def now_ms() -> float:
  return time.time() * 1000


class TestProviderText:
  def test_removes_nul_the_other_c0_controls_and_del(self) -> None:
    assert clean_provider_text("A\x00B\x01C\x1fD\x7fE\x0bF\x0cG") == "ABCDEFG"

  def test_keeps_tab_line_feed_carriage_return_and_ordinary_unicode(self) -> None:
    assert clean_provider_text("Rad 1\r\n\tÅlund & Søn") == "Rad 1\r\n\tÅlund & Søn"

  def test_cleans_strings_at_any_depth_and_leaves_other_values_alone(self) -> None:
    payload = {
      "invoiceNumber": "INV\x00-1",
      "totalAmount": 105.12,
      "paid": False,
      "journalEntryRef": None,
      "lineItems": [{"description": "Abonnemang\x00", "quantity": 1}],
      "tags": ["a\x02", 7],
    }
    before = copy.deepcopy(payload)
    assert clean_provider_payload(payload) == {
      **payload,
      "invoiceNumber": "INV-1",
      "lineItems": [{"description": "Abonnemang", "quantity": 1}],
      "tags": ["a", 7],
    }
    assert payload == before, "the parsed body must not be mutated"

  def test_passes_scalars_straight_through(self) -> None:
    assert [clean_provider_payload(value) for value in (42, None, "\x00")] == [42, None, ""]


def test_connection_rate_key_is_stable_distinct_and_never_the_raw_credential() -> None:
  assert connection_rate_key("token-a") == connection_rate_key("token-a")
  assert connection_rate_key("token-a") != connection_rate_key("token-b")
  assert "token-a" not in connection_rate_key("token-a")


@pytest.mark.asyncio
class TestLocalBucket:
  @pytest.fixture(autouse=True)
  def _no_redis(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rate_limit_http, "get_redis", lambda: None)

  async def test_grants_tokens_immediately_while_the_bucket_has_them(self) -> None:
    limiter = TokenBucketRateLimiter(RateLimitConfig(2, 1000))
    started = time.monotonic()
    await limiter.acquire("connection")
    await limiter.acquire("connection")
    assert time.monotonic() - started < 0.2

  async def test_serves_waiters_in_arrival_order_once_the_bucket_is_empty(self) -> None:
    limiter = TokenBucketRateLimiter(RateLimitConfig(1, 50))
    await limiter.acquire("connection")
    order: list[str] = []

    async def wait(name: str) -> None:
      await limiter.acquire("connection")
      order.append(name)

    started = time.monotonic()
    await asyncio.gather(*(wait(name) for name in "abc"))
    assert order == ["a", "b", "c"]
    assert time.monotonic() - started >= 0.13

  async def test_gives_each_connection_its_own_window(self) -> None:
    limiter = TokenBucketRateLimiter(RateLimitConfig(1, 300))
    await limiter.acquire("connection-a")
    waiting = asyncio.ensure_future(limiter.acquire("connection-a"))
    await limiter.acquire("connection-b")
    assert not waiting.done()
    await asyncio.wait_for(waiting, 2)

  async def test_drops_only_idle_buckets_when_the_map_is_full(self) -> None:
    limiter = TokenBucketRateLimiter(RateLimitConfig(1, 1000))
    for i in range(100):
      await limiter.acquire(f"connection-{i}")
    for i in range(99):
      limiter._local_buckets[f"connection-{i}"].last_used -= 61_000
    await limiter.acquire("one-more")
    assert set(limiter._local_buckets) == {"connection-99", "one-more"}


@pytest.mark.asyncio
class TestDistributedWindow:
  @pytest.fixture(autouse=True)
  def _fresh_redis_client(self) -> Iterator[None]:
    rate_limit_http.reset_for_tests()
    yield
    rate_limit_http.reset_for_tests()

  def window(self, monkeypatch: pytest.MonkeyPatch, answer: Callable[[], Any]) -> list[str]:
    calls: list[str] = []

    async def limit(_self: SlidingWindowLimiter, identifier: str) -> LimitOutcome:
      calls.append(identifier)
      return await answer()

    monkeypatch.setattr(SlidingWindowLimiter, "limit", limit)
    return calls

  async def test_counts_each_connection_in_its_own_redis_window_of_the_http_limiters_client(self) -> None:
    limiter = TokenBucketRateLimiter(RateLimitConfig(1, 60_000), prefix := f"ratelimit:test:{uuid4()}")
    await limiter.acquire("connection-a")
    await limiter.acquire("connection-b")
    redis = rate_limit_http.get_redis()
    assert redis is not None
    keys = [key async for key in redis.scan_iter(f"{prefix}:*")]
    assert sorted(key.split(":")[-2] for key in keys) == ["connection-a", "connection-b"]
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 500, "rate-limit", lambda: limiter.acquire("connection-a"))

  async def test_defers_when_the_reset_exceeds_its_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def full() -> LimitOutcome:
      return LimitOutcome(success=False, limit=1, remaining=0, reset=int(now_ms()) + 1000)

    calls = self.window(monkeypatch, full)
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 500, "rate-limit", lambda: TokenBucketRateLimiter(RateLimitConfig(1, 1000)).acquire("connection"))
    assert calls == ["connection"]

  async def test_cancels_a_pending_request_at_the_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled: list[bool] = []

    async def hang() -> LimitOutcome:
      try:
        await asyncio.sleep(3600)
      except asyncio.CancelledError:
        cancelled.append(True)
        raise
      raise AssertionError("unreachable")

    calls = self.window(monkeypatch, hang)
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 100, "rate-limit", lambda: TokenBucketRateLimiter(RateLimitConfig(1, 1000)).acquire("connection"))
    assert (len(calls), cancelled) == (1, [True])

  async def test_never_proceeds_just_because_a_wait_ended_if_redis_still_denies_a_permit(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def full() -> LimitOutcome:
      return LimitOutcome(success=False, limit=1, remaining=0, reset=int(now_ms()) + 200)

    calls = self.window(monkeypatch, full)
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 500, "rate-limit", lambda: TokenBucketRateLimiter(RateLimitConfig(1, 1000)).acquire("connection"))
    assert len(calls) == 3

  async def test_fails_open_without_a_budget_when_redis_does_not_answer(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def hang() -> LimitOutcome:
      await asyncio.sleep(3600)
      raise AssertionError("unreachable")

    monkeypatch.setattr(rate_limiter, "_FAIL_OPEN_SECONDS", 0.05)
    calls = self.window(monkeypatch, hang)
    await asyncio.wait_for(TokenBucketRateLimiter(RateLimitConfig(1, 1000)).acquire("connection"), 2)
    assert calls == ["connection"]


@pytest.fixture
def delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
  waited: list[float] = []

  async def wait(ms: float) -> None:
    waited.append(ms)

  monkeypatch.setattr(provider_retry, "wait_in_execution_budget", wait)
  return waited


@pytest.mark.asyncio
class TestWithRetry:
  async def test_backs_off_up_to_the_cap_and_raises_the_last_error(self, delays: list[float]) -> None:
    calls: list[int] = []

    async def fail() -> None:
      calls.append(len(calls))
      raise RuntimeError(f"attempt {len(calls)}")

    with pytest.raises(RuntimeError, match="attempt 5"):
      await with_retry(fail, RetryOptions(max_attempts=5, initial_delay_ms=1000, max_delay_ms=3000))
    assert delays == [1000, 2000, 3000, 3000]

  async def test_an_error_that_must_not_be_retried_is_raised_at_once(self, delays: list[float]) -> None:
    async def fail() -> None:
      raise RuntimeError("no")

    with pytest.raises(RuntimeError, match="no"):
      await with_retry(fail, RetryOptions(should_retry=lambda _error, _attempt: False))
    assert delays == []


@pytest.mark.asyncio
class TestFortnoxClient:
  @pytest.fixture(autouse=True)
  def _transport(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rate_limit_http, "get_redis", lambda: None)
    self.requests: list[httpx.Request] = []
    self.answers: list[httpx.Response] = []

    def handler(request: httpx.Request) -> httpx.Response:
      self.requests.append(request)
      return self.answers.pop(0)

    monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None))
    self.client = FortnoxClient("https://fortnox.example.test/3")

  async def test_returns_the_raw_bytes_and_response_content_type(self) -> None:
    self.answers = [httpx.Response(200, content=bytes([1, 2, 3]), headers={"Content-Type": "application/pdf"})]
    assert await self.client.get_binary("access-token", "/archive/file-1") == (bytes([1, 2, 3]), "application/pdf")
    [request] = self.requests
    assert str(request.url) == "https://fortnox.example.test/3/archive/file-1"
    assert request.headers["Authorization"] == "Bearer access-token"

  async def test_preserves_the_http_status_on_binary_request_failures(self) -> None:
    self.answers = [httpx.Response(404, text="missing")]
    with pytest.raises(FortnoxApiError, match="Fortnox API error: 404 Not Found") as info:
      await self.client.get_binary("access-token", "/archive/file-1")
    assert (info.value.status_code, info.value.body) == (404, "missing")

  async def test_reads_every_page_and_cleans_the_payload(self) -> None:
    def page(number: int, name: str) -> httpx.Response:
      return httpx.Response(200, json={"MetaInformation": {"@TotalPages": 2, "@CurrentPage": number}, "Assets": [{"Description": name}]})

    self.answers = [page(1, "Dator\x00"), page(2, "Bil")]
    items = await self.client.get_paginated("access-token", "/assets", "Assets", page_size=500, last_modified="2026-01-01 00:00")
    assert items == [{"Description": "Dator"}, {"Description": "Bil"}]
    assert [request.url.query.decode() for request in self.requests] == [f"page={n}&limit=500&lastmodified=2026-01-01+00%3A00" for n in (1, 2)]

  async def test_waits_as_long_as_a_429_asks_and_backs_off_on_a_5xx(self, delays: list[float]) -> None:
    self.answers = [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(503), httpx.Response(200, json={"ok": True})]
    assert await self.client.get("access-token", "/invoices") == {"ok": True}
    assert delays == [7000, 4000]
