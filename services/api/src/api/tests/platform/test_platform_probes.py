"""Port of src/app/api/health/__tests__/route.test.ts, plus GET /version, POST /log, the /log rate limit and the
idempotency cleanup cron (their routes had no tests in Accounted)."""

import json
import time
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
import structlog
from api import rate_limit
from api.common import endpoints
from api.common.port_stub import PortStub
from api.common.utils import utc_now
from api.idempotency import jobs as idempotency_jobs
from api.idempotency import store_idempotency_response
from api.models.platform import IdempotencyKey
from api.settings import Environment, settings
from api.tests.fixtures.pg import scalar, seed_company
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def _fresh_health_cache() -> Iterator[None]:
  endpoints.reset_health_cache()
  yield
  endpoints.reset_health_cache()


class TestGetHealth:
  @pytest.mark.asyncio
  async def test_reports_healthy_with_the_1_0_0_fallback_when_no_build_id_is_set(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RELEASE", "")
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["version"] == "1.0.0"
    assert isinstance(body["timestamp"], str)

  @pytest.mark.asyncio
  async def test_reports_the_commit_sha_prefix_as_version_when_release_is_set(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RELEASE", "abcdef1234567890abcdef1234567890abcdef12")
    body = (await client.get("/health")).json()
    assert body["status"] == "healthy"
    assert body["version"] == "abcdef123456"

  @pytest.mark.asyncio
  async def test_keeps_the_same_version_on_the_unhealthy_path(self, client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RELEASE", "abcdef1234567890abcdef1234567890abcdef12")

    async def failing(*args: Any, **kwargs: Any) -> Any:
      raise ConnectionError("terminating connection")

    monkeypatch.setattr(session, "execute", failing)
    response = await client.get("/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unhealthy"
    assert body["version"] == "abcdef123456"
    # Error details never reach the public body.
    assert "terminating" not in response.text

  @pytest.mark.asyncio
  async def test_serves_repeat_requests_from_the_cache(self, client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    first = await client.get("/health")

    async def failing(*args: Any, **kwargs: Any) -> Any:
      raise AssertionError("the cache should have answered")

    monkeypatch.setattr(session, "execute", failing)
    second = await client.get("/health")
    assert second.status_code == 200
    assert second.json() == first.json()


class TestGetVersion:
  @pytest.mark.asyncio
  async def test_returns_the_build_id_uncached(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[str | None] = []

    async def record(version: str | None) -> str | None:
      recorded.append(version)
      return version

    monkeypatch.setattr(settings, "RELEASE", "abcdef1234567890")
    monkeypatch.setattr(endpoints, "record_app_release", record)
    response = await client.get("/version")
    assert response.json() == {"id": "abcdef1234567890"}
    assert response.headers["cache-control"] == "no-store"
    assert recorded == ["abcdef1234567890"]

  @pytest.mark.asyncio
  async def test_is_empty_off_a_deploy_and_records_nothing(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def record(version: str | None) -> str | None:
      raise AssertionError("nothing to record")

    monkeypatch.setattr(settings, "RELEASE", "")
    monkeypatch.setattr(endpoints, "record_app_release", record)
    assert (await client.get("/version")).json() == {"id": ""}

  @pytest.mark.asyncio
  async def test_survives_the_unported_recorder(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def record(version: str | None) -> str | None:
      raise PortStub("src/lib/reports/app-releases.ts:recordAppRelease")

    monkeypatch.setattr(settings, "RELEASE", "abc")
    monkeypatch.setattr(endpoints, "record_app_release", record)
    assert (await client.get("/version")).status_code == 200


class LogSpy:
  def __init__(self) -> None:
    self.lines: list[tuple[str, dict[str, Any]]] = []

  def warn(self, message: str, *args: Any) -> None:
    fields: dict[str, Any] = {}
    for arg in args:
      fields.update(arg)
    self.lines.append((message, fields))


@pytest.fixture
def client_log(monkeypatch: pytest.MonkeyPatch) -> LogSpy:
  spy = LogSpy()
  monkeypatch.setattr(endpoints, "client_log", spy)
  return spy


class TestPostLog:
  @pytest.mark.asyncio
  async def test_logs_the_client_message_at_warn_level(self, client: httpx.AsyncClient, client_log: LogSpy) -> None:
    response = await client.post("/log", json={"message": "orgnr saknas", "extra": {"step": 2}})
    assert response.json() == {"ok": True}
    assert client_log.lines == [("client onboarding error", {"clientMessage": "orgnr saknas", "extra": {"step": 2}})]

  @pytest.mark.asyncio
  async def test_caps_the_message_and_the_serialized_extra(self, client: httpx.AsyncClient, client_log: LogSpy) -> None:
    await client.post("/log", json={"message": "x" * 5000, "extra": {"blob": "y" * 9000}})
    _, fields = client_log.lines[0]
    assert len(fields["clientMessage"]) == 2000
    assert fields["extra"] == {"truncated": True}

  @pytest.mark.asyncio
  async def test_logs_a_small_lone_surrogate_body_through_the_real_logger(self, client: httpx.AsyncClient) -> None:
    for body in ('{"message":"m","extra":{"s":"\\ud800"}}', '{"message":"\\ud800","extra":{"s":1}}'):
      response = await client.post("/log", content=body.encode(), headers={"content-type": "application/json"})
      assert response.status_code == 200
      assert response.json() == {"ok": True}
    # The production renderer writes the line as ASCII JSON, so the surrogate cannot break the write either.
    line = structlog.processors.JSONRenderer()(None, "warning", {"event": "client onboarding error", "extra": {"s": "\ud800"}})
    assert '"\\ud800"' in str(line)

  @pytest.mark.asyncio
  async def test_redacts_client_pii_in_the_logger_itself_without_the_structlog_processor(
    self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The route depends on lib/logger.ts redacting message and extra. create_logger does that while building the
    # record, before the structlog chain (and its observability_processor) ever sees it: capture at that boundary.
    from api.common import logger as logger_module

    monkeypatch.setattr(settings, "ENV", Environment.development)
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(logger_module, "_emit", emitted.append)
    response = await client.post(
      "/log", json={"message": "fel för 19900101-1234 anna@example.se", "extra": {"token": "abc", "note": "SE45 5000 0000 0583 9825 7466"}}
    )
    assert response.json() == {"ok": True}
    ((record,),) = [(r,) for r in emitted]
    assert (record["level"], record["module"], record["msg"]) == ("warn", "onboarding-client", "client onboarding error")
    assert "19900101-1234" not in record["clientMessage"] and "anna@example.se" not in record["clientMessage"]
    assert record["extra"]["token"] == "[REDACTED]"
    assert "5000" not in record["extra"]["note"]

  @pytest.mark.asyncio
  async def test_coerces_a_malformed_shape_instead_of_rejecting_it(self, client: httpx.AsyncClient, client_log: LogSpy) -> None:
    await client.post("/log", json={"message": 42})
    await client.post("/log", json=[1, 2])
    assert [fields for _, fields in client_log.lines] == [{"clientMessage": "client onboarding error"}, {"clientMessage": "client onboarding error"}]

  @pytest.mark.asyncio
  async def test_caps_an_extra_holding_a_lone_surrogate(self, client: httpx.AsyncClient, client_log: LogSpy) -> None:
    # JSON.stringify writes a lone surrogate as an ASCII \ud800 escape (6 code units), so the cap still applies.
    body = '{"message": "m", "extra": {"s": "' + "\\ud800" * 1400 + '"}}'
    response = await client.post("/log", content=body.encode(), headers={"content-type": "application/json"})
    assert response.json() == {"ok": True}
    assert client_log.lines[0][1]["extra"] == {"truncated": True}

  @pytest.mark.asyncio
  async def test_answers_400_for_a_body_that_is_not_json(self, client: httpx.AsyncClient, client_log: LogSpy) -> None:
    response = await client.post("/log", content=b"not json", headers={"content-type": "application/json"})
    assert response.status_code == 400
    assert response.json() == {"ok": False}
    assert client_log.lines == []

  @pytest.mark.asyncio
  @pytest.mark.parametrize("raw", [b'{"message": "x", "extra": NaN}', b'{"message": Infinity}', b"-Infinity"])
  async def test_answers_400_for_nan_and_infinity_as_request_json_does(self, client: httpx.AsyncClient, client_log: LogSpy, raw: bytes) -> None:
    response = await client.post("/log", content=raw, headers={"content-type": "application/json"})
    assert response.status_code == 400
    assert response.json() == {"ok": False}
    assert client_log.lines == []


class TestClientLogRateLimit:
  @pytest.mark.asyncio
  async def test_counts_per_24_network_at_30_a_minute(self) -> None:
    def scope(ip: str) -> dict[str, Any]:
      return {"type": "http", "path": "/log", "headers": [(b"x-real-ip", ip.encode())], "client": ("10.0.0.2", 1)}

    a, _ = await rate_limit._authenticate(scope("160.79.104.7"))
    b, _ = await rate_limit._authenticate(scope("160.79.104.200"))
    c, _ = await rate_limit._authenticate(scope("8.8.8.8"))
    assert a == b == "client-log:160.79.104.0/24"
    assert c != a
    rule = rate_limit._PRODUCTION_RULES[r"^/log$"][0]
    assert rule.minute == 30

  @pytest.mark.asyncio
  async def test_blocked_requests_get_the_swedish_body(self) -> None:
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
      sent.append(message)

    async def receive() -> dict[str, Any]:
      return {"type": "http.request"}

    await rate_limit.on_blocked(12)({"type": "http", "path": "/log", "headers": []}, receive, send)
    assert sent[0]["status"] == 429
    assert (b"retry-after", b"12") in sent[0]["headers"]
    assert (b"x-ratelimit-limit", b"30") in sent[0]["headers"]
    assert (b"x-ratelimit-remaining", b"0") in sent[0]["headers"]
    reset = int(dict(sent[0]["headers"])[b"x-ratelimit-reset"])
    assert int(time.time()) + 12 <= reset <= int(time.time()) + 14
    assert json.loads(sent[1]["body"]) == {"error": "För många förfrågningar. Försök igen om en stund."}


class TestIdempotencyCleanupCron:
  def test_runs_hourly_at_half_past_utc(self) -> None:
    from api.worker import scheduler_middleware

    triggers = [t for func, t in scheduler_middleware.cron_triggers if getattr(func, "__self__", None) and func.__self__.actor_name == "idempotency.cleanup"]
    assert len(triggers) == 1
    assert str(triggers[0]) == "cron[month='*', day='*', day_of_week='*', hour='*', minute='30']"
    assert str(triggers[0].timezone) == "UTC"

  @pytest.mark.asyncio
  async def test_sweeps_expired_keys(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    seeded = await seed_company(session)
    await store_idempotency_response(session, seeded.user_id, seeded.company_id, "old", "h", "success", {})
    await store_idempotency_response(session, seeded.user_id, seeded.company_id, "fresh", "h", "success", {})
    await session.execute(update(IdempotencyKey).where(IdempotencyKey.key == "old").values(expires_at=utc_now() - timedelta(hours=25)))

    class SessionContext:
      async def __aenter__(self) -> AsyncSession:
        return session

      async def __aexit__(self, *args: Any) -> None:
        return None

    monkeypatch.setattr(idempotency_jobs, "AsyncSessionMaker", SessionContext)
    await idempotency_jobs.idempotency_cleanup.__wrapped__()  # type: ignore[attr-defined]
    assert await scalar(session, "SELECT array_agg(key) FROM idempotency_keys") == ["fresh"]
