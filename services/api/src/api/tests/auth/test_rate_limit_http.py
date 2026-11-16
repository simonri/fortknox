"""Accounted's src/lib/auth/__tests__/rate-limit-http.test.ts against api.auth.rate_limit_http.

The TS mocked Upstash's Redis and Ratelimit; here the limiter runs its sliding window on the test Redis, under a
fresh prefix per test. "Not configured" is FORTKNOX_REDIS_HOST empty, NODE_ENV is FORTKNOX_ENV and
NEXT_PUBLIC_SELF_HOSTED is FORTKNOX_SELF_HOSTED. The four "credential names" cases (which of Upstash's three REST
credential pairs wins) have no counterpart: Fortknox's limiter uses its one Redis setting.
"""

import json
import math
import time
from collections.abc import Iterator
from uuid import uuid4

import pytest
from api.auth import rate_limit_http
from api.auth.rate_limit_http import check_rate_limit, is_rate_limiter_configured
from api.settings import Environment, settings
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  # Every test gets fresh module state (the TS reloaded the module for its once-per-process flag).
  rate_limit_http.reset_for_tests()
  monkeypatch.setattr(settings, "SELF_HOSTED", "")
  monkeypatch.setattr(settings, "ENV", Environment.production)
  yield
  rate_limit_http.reset_for_tests()


def opts(**overrides: object) -> dict:
  return {"prefix": f"test-{uuid4().hex}", "identifier": "ip:1", "max_requests": 5, "window_ms": 60_000, **overrides}


def errors(logs: list[dict]) -> list[dict]:
  return [entry for entry in logs if entry["log_level"] == "error"]


class TestRedisNotConfigured:
  @pytest.fixture(autouse=True)
  def no_redis(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "REDIS_HOST", "")

  async def test_fails_open_on_a_hosted_production_deployment_but_logs_one_error_with_the_alert_flag(self) -> None:
    base = opts()
    with capture_logs() as logs:
      assert (await check_rate_limit(**base)).ok is True
      assert (await check_rate_limit(**{**base, "identifier": "ip:2"})).ok is True
      assert (await check_rate_limit(**{**base, "prefix": "other"})).ok is True
    reported = errors(logs)
    assert len(reported) == 1
    assert "FORTKNOX_REDIS_HOST" in reported[0]["event"]
    assert "failing open" in reported[0]["event"]
    assert reported[0]["alert"] is True
    assert rate_limit_http._redis is None

  async def test_stays_quiet_on_a_self_hosted_deployment(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    with capture_logs() as logs:
      assert (await check_rate_limit(**opts())).ok is True
    assert errors(logs) == []

  async def test_stays_quiet_outside_production(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.development)
    with capture_logs() as logs:
      assert (await check_rate_limit(**opts())).ok is True
    assert errors(logs) == []

  async def test_reports_the_limiter_as_not_configured(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_rate_limiter_configured() is False
    monkeypatch.setattr(settings, "REDIS_HOST", "127.0.0.1")
    assert is_rate_limiter_configured() is True


class TestRedisConfigured:
  async def test_allows_the_request_when_the_sliding_window_has_room_and_logs_nothing(self) -> None:
    base = opts()
    with capture_logs() as logs:
      assert (await check_rate_limit(**base)).ok is True
    assert errors(logs) == []
    window = int(time.time() * 1000) // 60_000
    assert await rate_limit_http._redis.get(f"{base['prefix']}:ip:1:{window}") == "1"  # type: ignore[union-attr]

  async def test_returns_a_swedish_429_with_retry_after_and_x_ratelimit_headers_when_blocked(self) -> None:
    base = opts(max_requests=1)
    assert (await check_rate_limit(**base)).ok is True
    result = await check_rate_limit(**base)
    assert result.ok is False
    assert result.response is not None
    assert result.response.status_code == 429
    assert json.loads(bytes(result.response.body)) == {"error": "För många förfrågningar. Försök igen om en stund."}
    reset = (int(time.time() * 1000) // 60_000 + 1) * 60_000
    retry_after = int(result.response.headers["Retry-After"])
    assert 1 <= retry_after <= 60
    assert abs(retry_after - math.ceil((reset - time.time() * 1000) / 1000)) <= 1
    assert result.response.headers["X-RateLimit-Limit"] == "1"
    assert result.response.headers["X-RateLimit-Remaining"] == "0"
    assert result.response.headers["X-RateLimit-Reset"] == str(math.ceil(reset / 1000))

  async def test_reuses_one_limiter_per_prefix_limit_window_triple(self, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[str] = []
    real = rate_limit_http.create_redis

    def counting(name: str):
      created.append(name)
      return real(name)  # type: ignore[arg-type]

    monkeypatch.setattr(rate_limit_http, "create_redis", counting)
    base = opts()
    await check_rate_limit(**base)
    await check_rate_limit(**{**base, "identifier": "ip:9"})
    await check_rate_limit(**{**base, "max_requests": 50})
    assert len(rate_limit_http._limiters) == 2
    assert created == ["rate-limit"]
