"""Port of src/lib/http/__tests__/execution-budget.test.ts.

The TS ran on vitest fake timers; these run on real time with deadlines of a few tens of milliseconds. Four of the
seven cases drive the import_export provider clients (withRetry, TokenBucketRateLimiter, FortnoxClient), which are
stubs until that module lands: they are ported as written and marked needs_stub, and each has a counterpart here
that drives the same budget primitive the provider code goes through (wait_in_execution_budget for withRetry's delay,
wait_for_execution_turn for the limiter's queue, fetch_in_execution_budget for the client's request and body).
"""

import asyncio
import time
from collections.abc import AsyncIterator

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.execution_budget import (
  ExecutionBudgetExceeded,
  execution_budget_signal,
  fetch_in_execution_budget,
  query_in_execution_budget,
  wait_for_execution_turn,
  wait_in_execution_budget,
  with_execution_deadline,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def now_ms() -> float:
  return time.time() * 1000


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch):
  """Route api.common.fetch's shared client through a handler the test sets."""

  def install(handler) -> None:
    monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None))

  return install


class TestExecutionDeadlinesReachTheActualWork:
  @pytest.mark.asyncio
  async def test_does_not_invoke_an_operation_after_the_deadline(self) -> None:
    calls: list[int] = []

    async def operation() -> None:
      calls.append(1)

    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms(), "test", operation)
    assert calls == []

  @pytest.mark.needs_stub("api.migration_providers.service.with_retry")
  @pytest.mark.asyncio
  async def test_rejects_a_retry_delay_that_cannot_fit_without_scheduling_another_attempt(self) -> None:
    from api.migration_providers.service import RetryOptions, with_retry

    calls: list[int] = []

    async def operation() -> None:
      calls.append(1)
      raise RuntimeError("transient")

    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 100, "listing", lambda: with_retry(operation, RetryOptions(initial_delay_ms=2000)))
    await asyncio.sleep(0.2)
    assert calls == [1]

  @pytest.mark.asyncio
  async def test_a_delay_that_cannot_fit_is_refused_before_it_starts(self) -> None:
    """Counterpart of the withRetry case: the delay withRetry waits through wait_in_execution_budget."""
    started = time.monotonic()
    with pytest.raises(ExecutionBudgetExceeded) as info:
      await with_execution_deadline(now_ms() + 100, "listing", lambda: wait_in_execution_budget(2000))
    assert info.value.stage == "listing"
    assert time.monotonic() - started < 0.05

  @pytest.mark.asyncio
  async def test_reports_a_server_statement_timeout_as_a_budget_deferral(self) -> None:
    async def query() -> dict:
      return {"data": None, "error": {"code": "57014", "message": "statement timeout"}}

    with pytest.raises(ExecutionBudgetExceeded) as info:
      await with_execution_deadline(now_ms() + 10_000, "candidates", lambda: query_in_execution_budget(query()))
    assert info.value.name == "ExecutionBudgetExceeded"
    assert info.value.stage == "candidates"

  @pytest.mark.asyncio
  async def test_a_real_postgres_statement_timeout_is_a_budget_deferral(self, session: AsyncSession) -> None:
    async def query() -> None:
      async with session.begin_nested():
        await session.execute(text("SET LOCAL statement_timeout = 1"))
        await session.execute(text("SELECT pg_sleep(1)"))

    with pytest.raises(ExecutionBudgetExceeded) as info:
      await with_execution_deadline(now_ms() + 10_000, "candidates", lambda: query_in_execution_budget(query()))
    assert info.value.stage == "candidates"

  @pytest.mark.needs_stub("api.migration_providers.service.FortnoxClient")
  @pytest.mark.asyncio
  async def test_aborts_the_fortnox_request_and_never_retries_the_invocation_deadline(self, transport) -> None:
    from api.migration_providers.service import FortnoxClient

    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
      requests.append(request)
      await asyncio.sleep(3600)
      raise AssertionError("unreachable")

    transport(handler)
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 100, "listing", lambda: FortnoxClient().get("test-token", "/invoices"))
    await asyncio.sleep(0.2)
    assert len(requests) == 1

  @pytest.mark.asyncio
  async def test_a_hanging_request_is_aborted_at_the_deadline(self, transport) -> None:
    """Counterpart of the FortnoxClient case: the request the client sends through fetch_in_execution_budget."""
    requests: list[httpx.Request] = []
    cancelled: list[bool] = []

    async def handler(request: httpx.Request) -> httpx.Response:
      requests.append(request)
      try:
        await asyncio.sleep(3600)
      except asyncio.CancelledError:
        cancelled.append(True)
        raise
      raise AssertionError("unreachable")

    transport(handler)
    started = time.monotonic()
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 100, "listing", lambda: fetch_in_execution_budget("https://api.fortnox.se/3/invoices"))
    assert time.monotonic() - started < 1
    assert len(requests) == 1
    assert cancelled == [True]

  @pytest.mark.needs_stub("api.migration_providers.service.TokenBucketRateLimiter")
  @pytest.mark.asyncio
  async def test_does_not_let_a_cancelled_local_waiter_consume_a_later_token(self) -> None:
    from api.migration_providers.service import RateLimitConfig, TokenBucketRateLimiter

    limiter = TokenBucketRateLimiter(RateLimitConfig(max_requests=1, window_ms=1000))
    await limiter.acquire("connection")
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 100, "limiter", lambda: limiter.acquire("connection"))
    await asyncio.wait_for(limiter.acquire("connection"), timeout=1.5)

  @pytest.mark.asyncio
  async def test_a_queued_turn_stops_being_waited_for_at_the_deadline(self) -> None:
    """Counterpart of the limiter case: the limiter's queue is waited for through wait_for_execution_turn, which
    detaches from the turn without consuming it."""
    turn: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 50, "limiter", lambda: wait_for_execution_turn(turn))
    assert not turn.done()
    turn.set_result("token")
    assert await wait_for_execution_turn(turn) == "token"

  @pytest.mark.needs_stub("api.migration_providers.service.FortnoxClient")
  @pytest.mark.asyncio
  async def test_cancels_a_stalled_response_body_even_when_provider_headers_arrived_immediately(self, transport) -> None:
    from api.migration_providers.service import FortnoxClient

    requests: list[httpx.Request] = []
    transport(_stalled_body_handler(requests))
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 100, "listing-body", lambda: FortnoxClient().get("test-token", "/invoices"))
    assert len(requests) == 1

  @pytest.mark.asyncio
  async def test_a_stalled_body_is_cancelled_after_the_headers_arrived(self, transport) -> None:
    """Counterpart of the stalled-body case: the budget's signal stays on the body the caller reads."""
    requests: list[httpx.Request] = []
    transport(_stalled_body_handler(requests))

    async def read() -> bytes:
      response = await fetch_in_execution_budget("https://api.fortnox.se/3/invoices")
      assert response.status_code == 200
      return await response.aread()

    started = time.monotonic()
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 100, "listing-body", read)
    assert time.monotonic() - started < 1
    assert len(requests) == 1

  @pytest.mark.asyncio
  async def test_keeps_overlapping_callers_and_nested_deadlines_independent(self) -> None:
    signals: dict[str, object] = {}

    async def a() -> None:
      signals["a"] = execution_budget_signal()
      await wait_in_execution_budget(50)

    async def b() -> None:
      signals["b"] = execution_budget_signal()
      await wait_in_execution_budget(200)
      assert signals["b"].aborted is False  # type: ignore[attr-defined]

    await asyncio.gather(with_execution_deadline(now_ms() + 100, "a", a), with_execution_deadline(now_ms() + 1000, "b", b))
    assert signals["a"] is not signals["b"]
    assert execution_budget_signal() is None


def _stalled_body_handler(requests: list[httpx.Request]):
  async def handler(request: httpx.Request) -> httpx.Response:
    requests.append(request)

    async def body() -> AsyncIterator[bytes]:
      yield b'{"Invoices":'
      await asyncio.sleep(3600)

    return httpx.Response(200, headers={"Content-Type": "application/json"}, content=body())

  return handler
