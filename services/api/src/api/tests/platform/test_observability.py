"""Ports of src/lib/observability/__tests__/{is-client-disconnect,redact,sink,timing-headers}.test.ts."""

from typing import Any

import pytest
from api.common.abort import DOMException
from api.common.js_error import error_with
from api.common.observability.is_client_disconnect import is_client_disconnect_error
from api.common.observability.redact import REDACTED, redact, redact_string
from api.common.observability.sink import (
  ObservabilityContext,
  ObservabilityLevel,
  capture_exception,
  capture_message,
  flush_observability,
  get_environment,
  get_observability_sink,
  get_release,
  is_observability_configured,
  noop_sink,
  register_observability_sink,
  reset_observability_sink,
)
from api.common.observability.timing_headers import should_expose_timing_headers
from api.settings import Environment, settings

# ── is-client-disconnect.test.ts ─────────────────────────────────────────────────────────────────────────────


class TestIsClientDisconnectError:
  def test_matches_reacts_cancel_error_for_a_stream_the_client_closed(self) -> None:
    assert is_client_disconnect_error(Exception("The destination stream closed early."))

  def test_matches_the_sibling_cancel_error_react_raises_on_a_write_failure(self) -> None:
    assert is_client_disconnect_error(Exception("The destination stream errored while writing data."))

  def test_matches_nexts_own_response_aborted_error_by_name(self) -> None:
    assert is_client_disconnect_error(error_with("The response was aborted", name="ResponseAborted"))

  def test_does_not_match_an_ordinary_error(self) -> None:
    assert not is_client_disconnect_error(Exception("boom"))
    assert not is_client_disconnect_error(TypeError("fetch failed"))

  def test_does_not_match_a_real_provider_timeout_or_socket_reset(self) -> None:
    assert not is_client_disconnect_error(DOMException("Aborted", "AbortError"))
    assert not is_client_disconnect_error(error_with("socket hang up", code="ECONNRESET"))
    assert not is_client_disconnect_error(error_with("Premature close", code="ERR_STREAM_PREMATURE_CLOSE"))

  def test_matches_the_message_exactly_so_a_real_error_cannot_hide_behind_the_phrase(self) -> None:
    assert not is_client_disconnect_error(Exception("Supabase query failed: The destination stream closed early."))

  def test_is_false_for_anything_that_is_not_an_error_object(self) -> None:
    for value in (None, "The destination stream closed early.", 42):
      assert not is_client_disconnect_error(value)


# ── redact.test.ts ──────────────────────────────────────────────────────────────────────────────────────────


class TestRedactString:
  def test_replaces_the_whole_string_when_a_personnummer_appears(self) -> None:
    assert redact_string("payment for 800101-1234 failed") == REDACTED
    assert redact_string("customer 19800101-1234") == REDACTED

  def test_preserves_uuids(self) -> None:
    s = "company 57484518-3409-4b29-9d23-5d22f08bda63 ok"
    assert redact_string(s) == s

  def test_scrubs_gnubok_api_keys_in_place_keeping_the_rest_of_the_line(self) -> None:
    assert redact_string("auth failed for key gnubok_sk_live_abc123 on /v1") == "auth failed for key [REDACTED_API_KEY] on /v1"
    assert redact_string("invite gnubok_inv_XyZ_9 expired") == "invite [REDACTED_API_KEY] expired"

  def test_scrubs_swedish_ibans_compact_and_space_grouped(self) -> None:
    assert redact_string("payout to SE4550000000058398257466 bounced") == "payout to [REDACTED_IBAN] bounced"
    assert redact_string("iban SE45 5000 0000 0583 9825 7466 rejected") == "iban [REDACTED_IBAN] rejected"

  def test_scrubs_email_addresses_in_place(self) -> None:
    assert redact_string("reminder sent to anna.svensson@example.com just now") == "reminder sent to [REDACTED_EMAIL] just now"

  def test_does_not_mistake_package_specs_for_emails(self) -> None:
    s = "installing @anthropic-ai/bedrock-sdk@0.29.1"
    assert redact_string(s) == s

  def test_scrubs_several_kinds_of_secret_in_one_string(self) -> None:
    assert (
      redact_string("key gnubok_sk_live_secret1 for anna@example.com on SE4550000000058398257466")
      == "key [REDACTED_API_KEY] for [REDACTED_EMAIL] on [REDACTED_IBAN]"
    )

  def test_is_idempotent_a_second_pass_changes_nothing(self) -> None:
    for value in (
      "key gnubok_sk_live_secret1 for anna@example.com on SE4550000000058398257466",
      "payment for 800101-1234 failed",
      "plain harmless message",
    ):
      once = redact_string(value)
      assert redact_string(once) == once


def _raised(error: Exception) -> Exception:
  try:
    raise error
  except Exception as caught:
    return caught


class TestRedactOnErrors:
  def test_keeps_a_stack_on_the_serialized_error_in_production(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    out = redact(_raised(Exception("clean failure")))
    assert out["name"] == "Error"
    assert out["message"] == "clean failure"
    assert isinstance(out["stack"], str)
    assert "clean failure" in out["stack"]

  def test_redacts_the_stack_like_any_other_string(self) -> None:
    # The first stack line carries the message, so a personnummer in the message nukes the whole stack.
    out_pii = redact(_raised(Exception("no match for 800101-1234")))
    assert out_pii["message"] == REDACTED
    assert out_pii["stack"] == REDACTED

    # Substring secrets are scrubbed in place: the frames stay readable. Python has a stack only once the error
    # is raised, so the error is raised and caught first; the frames read "    at <function> (<file>:<line>)".
    out_key = redact(_raised(Exception("bad key gnubok_sk_live_abc")))
    assert out_key["message"] == "bad key [REDACTED_API_KEY]"
    assert "[REDACTED_API_KEY]" in out_key["stack"]
    assert "gnubok_sk_live_abc" not in out_key["stack"]
    assert "at " in out_key["stack"]


# ── sink.test.ts ────────────────────────────────────────────────────────────────────────────────────────────


class FakeSink:
  name = "fake"

  def __init__(self) -> None:
    self.events: list[dict[str, Any]] = []
    self.flushes: list[int] = []

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None:
    self.events.append({"kind": "exception", "error": error, "context": context})

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    self.events.append({"kind": "message", "message": message, "level": level, "context": context})

  async def flush(self, timeout_ms: int | None = None) -> bool:
    self.flushes.append(timeout_ms if timeout_ms is not None else -1)
    return True


class BrokenSink:
  name = "broken"

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None:
    raise RuntimeError("provider down")

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    raise RuntimeError("provider down")

  async def flush(self, timeout_ms: int | None = None) -> bool:
    raise RuntimeError("provider down")


@pytest.fixture(autouse=False)
def clean_sink(monkeypatch: pytest.MonkeyPatch):
  reset_observability_sink()
  for name in ("OBSERVABILITY_RELEASE", "OBSERVABILITY_ENVIRONMENT", "RELEASE"):
    monkeypatch.setattr(settings, name, "")
  yield
  reset_observability_sink()


@pytest.mark.usefixtures("clean_sink")
class TestObservabilitySink:
  def test_defaults_to_the_no_op_sink_and_reports_itself_as_unconfigured(self) -> None:
    assert get_observability_sink() is noop_sink
    assert not is_observability_configured()
    capture_exception(Exception("boom"))
    capture_message("hello", "error")

  def test_registers_an_adapter_and_routes_events_to_it(self) -> None:
    sink = FakeSink()
    register_observability_sink(sink)
    assert is_observability_configured()
    capture_message("something happened", "warning", {"operation": "test.op"})
    assert len(sink.events) == 1
    assert sink.events[0]["kind"] == "message"
    assert sink.events[0]["message"] == "something happened"
    assert sink.events[0]["level"] == "warning"
    assert sink.events[0]["context"]["operation"] == "test.op"

  def test_reset_restores_the_no_op_default(self) -> None:
    sink = FakeSink()
    register_observability_sink(sink)
    reset_observability_sink()
    capture_message("after reset", "error")
    assert sink.events == []
    assert not is_observability_configured()

  def test_serializes_errors_before_they_reach_the_adapter(self) -> None:
    sink = FakeSink()
    register_observability_sink(sink)
    capture_exception(error_with("database exploded", code="23505"), {"operation": "test.op"})
    error = sink.events[0]["error"]
    assert not isinstance(error, BaseException)
    assert error["name"] == "Error"
    assert error["message"] == "database exploded"
    assert error["code"] == "23505"

  def test_redacts_denylisted_keys_in_context_before_the_adapter_sees_them(self) -> None:
    sink = FakeSink()
    register_observability_sink(sink)
    capture_message(
      "login failed",
      "error",
      {
        "user": "alice",
        "personnummer": "800101-1234",
        "headers": {"authorization": "Bearer abc", "cookie": "sess=xyz"},
        "nested": {"payload": {"password": "hunter2", "iban": "SE1234567890"}},
      },
    )
    ctx = sink.events[0]["context"]
    assert ctx["personnummer"] == REDACTED
    assert ctx["headers"]["authorization"] == REDACTED
    assert ctx["headers"]["cookie"] == REDACTED
    assert ctx["nested"]["payload"]["password"] == REDACTED
    assert ctx["nested"]["payload"]["iban"] == REDACTED
    assert ctx["user"] == "alice"

  def test_redacts_personnummer_shaped_strings_in_messages_errors_and_context_values(self) -> None:
    sink = FakeSink()
    register_observability_sink(sink)
    capture_message("failed for 19800101-1234", "error", {"note": "customer 800101-1234 blocked"})
    capture_exception(Exception("no match for 800101-1234"), {"note": "ok"})
    assert sink.events[0]["message"] == REDACTED
    assert sink.events[0]["context"]["note"] == REDACTED
    assert sink.events[1]["error"]["message"] == REDACTED

  def test_preserves_uuids_which_are_not_personnummer(self) -> None:
    sink = FakeSink()
    register_observability_sink(sink)
    capture_message("ok", "info", {"companyId": "57484518-3409-4b29-9d23-5d22f08bda63"})
    assert sink.events[0]["context"]["companyId"] == "57484518-3409-4b29-9d23-5d22f08bda63"

  def test_stamps_release_environment_and_runtime_and_callers_cannot_override_them(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RELEASE", "abc123sha")
    monkeypatch.setattr(settings, "OBSERVABILITY_ENVIRONMENT", "preview")
    sink = FakeSink()
    register_observability_sink(sink)
    capture_message("tagged", "error", {"release": "spoofed", "environment": "spoofed"})
    ctx = sink.events[0]["context"]
    assert ctx["release"] == "abc123sha"
    assert ctx["environment"] == "preview"
    assert ctx["runtime"] == "server"

  def test_reads_the_release_from_the_deploy_tag_with_the_explicit_override_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # Accounted fell back OBSERVABILITY_RELEASE > NEXT_PUBLIC_BUILD_ID > VERCEL_GIT_COMMIT_SHA; Fortknox has one
    # deploy tag (FORTKNOX_RELEASE) under the override.
    assert get_release() is None
    monkeypatch.setattr(settings, "RELEASE", "build-sha")
    assert get_release() == "build-sha"
    monkeypatch.setattr(settings, "OBSERVABILITY_RELEASE", "explicit")
    assert get_release() == "explicit"

  def test_derives_the_environment_from_the_app_environment_when_no_override_is_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    assert get_environment() == "production"

  def test_never_lets_a_throwing_adapter_escape_into_the_caller(self) -> None:
    register_observability_sink(BrokenSink())
    capture_exception(Exception("app error"))
    capture_message("app message", "error")

  @pytest.mark.asyncio
  async def test_flush_returns_true_by_default_and_false_when_the_adapter_rejects(self) -> None:
    assert await flush_observability() is True
    sink = FakeSink()
    register_observability_sink(sink)
    assert await flush_observability(500) is True
    assert sink.flushes == [500]
    register_observability_sink(BrokenSink())
    assert await flush_observability() is False


# ── timing-headers.test.ts ──────────────────────────────────────────────────────────────────────────────────


class TestShouldExposeTimingHeaders:
  @pytest.mark.parametrize(
    ("env", "expected"),
    [
      # Accounted: VERCEL_ENV decided on Vercel, NODE_ENV elsewhere; Fortknox has the one FORTKNOX_ENV.
      ({"FORTKNOX_ENV": "production"}, False),
      ({"FORTKNOX_ENV": "development"}, True),
      ({"FORTKNOX_ENV": "testing"}, True),
      ({}, True),
    ],
  )
  def test_production_hides_them_and_every_other_environment_shows_them(self, env: dict[str, str], expected: bool) -> None:
    assert should_expose_timing_headers(env) is expected

  def test_expose_timing_headers_true_opts_production_back_in(self) -> None:
    assert should_expose_timing_headers({"FORTKNOX_ENV": "production", "FORTKNOX_EXPOSE_TIMING_HEADERS": "true"}) is True

  def test_treats_anything_but_the_literal_true_as_not_opted_in(self) -> None:
    for value in ("1", "yes", "TRUE", ""):
      assert should_expose_timing_headers({"FORTKNOX_ENV": "production", "FORTKNOX_EXPOSE_TIMING_HEADERS": value}) is False

  def test_reads_the_settings_on_every_call_when_called_without_an_argument(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    monkeypatch.setattr(settings, "EXPOSE_TIMING_HEADERS", "")
    assert should_expose_timing_headers() is False
    monkeypatch.setattr(settings, "EXPOSE_TIMING_HEADERS", "true")
    assert should_expose_timing_headers() is True
