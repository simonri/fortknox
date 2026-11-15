"""Ports of src/lib/analytics/__tests__/enabled.test.ts and identity-hash.test.ts (the server half), plus the
PostHog sink and request-error capture."""

import hashlib
import hmac
import threading
from typing import Any

import pytest
from api.common.analytics import enabled as enabled_module
from api.common.analytics import posthog_observability, posthog_server, request_errors
from api.common.analytics.enabled import POSTHOG_TOKEN_SETTING, is_analytics_enabled, warn_if_analytics_misconfigured
from api.common.analytics.identity_hash import compute_identity_hash
from api.settings import Environment, settings
from starlette.requests import ClientDisconnect

USER = "3f7c1d2e-0000-4000-8000-abcdefabcdef"


class Warnings:
  def __init__(self) -> None:
    self.messages: list[str] = []

  def warning(self, message: str, **_: Any) -> None:
    self.messages.append(message)


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> Warnings:
  spy = Warnings()
  monkeypatch.setattr(enabled_module, "log", spy)
  return spy


def configure(monkeypatch: pytest.MonkeyPatch, *, self_hosted: str, token: str, env: Environment | None = None) -> None:
  monkeypatch.setattr(settings, "SELF_HOSTED", self_hosted)
  monkeypatch.setattr(settings, "POSTHOG_PROJECT_TOKEN", token)
  if env is not None:
    monkeypatch.setattr(settings, "ENV", env)


class TestIsAnalyticsEnabled:
  def test_returns_false_when_self_hosted_even_with_a_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch, self_hosted="true", token="phc_test")
    assert is_analytics_enabled() is False

  def test_returns_true_when_a_token_is_set_and_not_self_hosted(self, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch, self_hosted="false", token="phc_test")
    assert is_analytics_enabled() is True

  def test_returns_false_when_the_token_is_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch, self_hosted="false", token="")
    assert is_analytics_enabled() is False


class TestWarnIfAnalyticsMisconfigured:
  def test_returns_true_and_stays_quiet_when_configured(self, monkeypatch: pytest.MonkeyPatch, warnings: Warnings) -> None:
    configure(monkeypatch, self_hosted="false", token="phc_test")
    assert warn_if_analytics_misconfigured() is True
    assert warnings.messages == []

  def test_warns_in_development_when_the_token_is_missing(self, monkeypatch: pytest.MonkeyPatch, warnings: Warnings) -> None:
    configure(monkeypatch, self_hosted="false", token="", env=Environment.development)
    assert warn_if_analytics_misconfigured() is False
    assert len(warnings.messages) == 1
    assert POSTHOG_TOKEN_SETTING in warnings.messages[0]

  def test_stays_silent_in_production_when_the_token_is_missing(self, monkeypatch: pytest.MonkeyPatch, warnings: Warnings) -> None:
    configure(monkeypatch, self_hosted="false", token="", env=Environment.production)
    assert warn_if_analytics_misconfigured() is False
    assert warnings.messages == []

  def test_stays_silent_on_self_hosted(self, monkeypatch: pytest.MonkeyPatch, warnings: Warnings) -> None:
    configure(monkeypatch, self_hosted="true", token="", env=Environment.development)
    assert warn_if_analytics_misconfigured() is False
    assert warnings.messages == []


class TestComputeIdentityHash:
  def test_returns_none_when_the_secret_is_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTHOG_SECRET_API_KEY", "")
    assert compute_identity_hash(USER) is None

  def test_returns_none_for_an_empty_distinct_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTHOG_SECRET_API_KEY", "phs_secret")
    assert compute_identity_hash("") is None

  def test_matches_hmac_sha256_in_hex_as_posthog_expects(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTHOG_SECRET_API_KEY", "phs_secret")
    expected = hmac.new(b"phs_secret", USER.encode(), hashlib.sha256).hexdigest()
    assert compute_identity_hash(USER) == expected
    assert len(expected) == 64

  def test_is_stable_across_calls_for_the_same_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTHOG_SECRET_API_KEY", "phs_secret")
    assert compute_identity_hash(USER) == compute_identity_hash(USER)

  def test_differs_per_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTHOG_SECRET_API_KEY", "phs_secret")
    assert compute_identity_hash(USER) != compute_identity_hash(USER.replace("3f7c", "4a8d"))

  def test_changes_when_the_key_is_rotated(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTHOG_SECRET_API_KEY", "phs_old")
    before = compute_identity_hash(USER)
    monkeypatch.setattr(settings, "POSTHOG_SECRET_API_KEY", "phs_new")
    assert compute_identity_hash(USER) != before

  def test_never_echoes_the_secret_into_its_output(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTHOG_SECRET_API_KEY", "phs_supersecretvalue")
    assert "supersecretvalue" not in (compute_identity_hash(USER) or "")


class FakePostHog:
  def __init__(self) -> None:
    self.exceptions: list[tuple[BaseException, dict[str, Any]]] = []
    self.events: list[tuple[str, dict[str, Any]]] = []
    self.flush_threads: list[int] = []

  def capture_exception(self, exception: BaseException, **kwargs: Any) -> None:
    self.exceptions.append((exception, kwargs))

  def capture(self, event: str, **kwargs: Any) -> None:
    self.events.append((event, kwargs))

  def flush(self) -> None:
    self.flush_threads.append(threading.get_ident())


class TestPostHogSink:
  def test_attributes_errors_and_log_lines_to_the_context_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakePostHog()
    monkeypatch.setattr(posthog_observability, "get_posthog_server", lambda: fake)
    sink = posthog_observability.PostHogSink()
    sink.capture_exception("boom", {"user_id": "u1", "requestId": "r"})
    sink.capture_message("slow", "warn", {"distinct_id": None, "userId": "u2"})
    sink.capture_message("anon", "error", {})
    error, kwargs = fake.exceptions[0]
    assert str(error) == "boom"
    assert kwargs == {"distinct_id": "u1", "properties": {"user_id": "u1", "requestId": "r"}}
    # distinct_id ?? user_id ?? userId: an explicit null falls through to the next key.
    assert fake.events[0] == ("$log", {"distinct_id": "u2", "properties": {"distinct_id": None, "userId": "u2", "message": "slow", "level": "warn"}})
    assert fake.events[1][1]["distinct_id"] == "server"

  def test_never_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Any:
      raise RuntimeError("posthog down")

    monkeypatch.setattr(posthog_observability, "get_posthog_server", broken)
    sink = posthog_observability.PostHogSink()
    sink.capture_exception(ValueError("x"), {})
    sink.capture_message("m", "error", {})


class TestRequestErrorCapture:
  @pytest.mark.asyncio
  async def test_captures_with_the_posthog_distinct_id_header_and_skips_client_disconnects(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakePostHog()
    monkeypatch.setattr(request_errors, "get_posthog_server", lambda: fake)
    scope = {"type": "http", "path": "/invoices", "method": "POST", "headers": [(b"x-posthog-distinct-id", b"ph-123")]}
    await request_errors.capture_request_error(RuntimeError("db down"), scope)
    await request_errors.capture_request_error(ClientDisconnect(), scope)
    assert len(fake.exceptions) == 1
    assert fake.exceptions[0][1] == {"distinct_id": "ph-123", "properties": {"path": "/invoices", "method": "POST"}}


class TestPostHogFlushOffTheLoop:
  """Accounted awaited posthog-node's async flush; Posthog.flush is blocking network I/O, so it runs in a thread."""

  @pytest.mark.asyncio
  async def test_request_error_capture_and_the_sink_flush_in_a_worker_thread(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakePostHog()
    monkeypatch.setattr(posthog_server, "_client", fake)
    monkeypatch.setattr(request_errors, "get_posthog_server", lambda: fake)
    scope = {"type": "http", "path": "/x", "method": "GET", "headers": []}
    await request_errors.capture_request_error(RuntimeError("boom"), scope)
    assert await posthog_observability.PostHogSink().flush() is True
    loop_thread = threading.get_ident()
    assert len(fake.flush_threads) == 2
    assert all(t != loop_thread for t in fake.flush_threads)

  def test_the_client_keeps_the_default_flush_interval(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # flush_interval=0 makes posthog-python's consumer thread spin on an empty queue (a full core when idle).
    seen: dict[str, Any] = {}

    class Recorder:
      def __init__(self, *args: Any, **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr(posthog_server, "Posthog", Recorder)
    monkeypatch.setattr(posthog_server, "_client", None)
    monkeypatch.setattr(posthog_server, "is_analytics_enabled", lambda: True)
    assert isinstance(posthog_server.get_posthog_server(), Recorder)
    assert seen["flush_at"] == 1
    assert "flush_interval" not in seen
