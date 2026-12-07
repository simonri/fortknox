"""Ports of src/lib/observability/__tests__/{is-client-disconnect,redact,sink,timing-headers}.test.ts."""

import asyncio
import time
from typing import Any

import pytest
from api.common.abort import DOMException
from api.common.invariants.org_number import FilingIdentityError
from api.common.js_error import error_with
from api.common.observability.is_client_disconnect import is_client_disconnect_error
from api.common.observability.redact import REDACTED, describe_thrown, redact, redact_request_path, redact_string, redacted_error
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

  def test_scrubs_api_keys_in_place_keeping_the_rest_of_the_line(self) -> None:
    assert redact_string("auth failed for key gnubok_sk_live_abc123 on /v1") == "auth failed for key [REDACTED_API_KEY] on /v1"
    assert redact_string("invite gnubok_inv_XyZ_9 expired") == "invite [REDACTED_API_KEY] expired"

  def test_masks_a_whole_base64url_credential_hyphens_included(self) -> None:
    # Half of all keys contain a '-': the pattern used to stop there.
    key = "gnubok_sk_aB3-dE_f9-Zz0QwErTy-12"
    out = redact_string(f"auth failed for key {key} on /v1")
    assert out == "auth failed for key [REDACTED_API_KEY] on /v1"
    assert "dE_f9" not in out
    assert "12" not in out

  def test_masks_refresh_tokens_and_connector_keys_too(self) -> None:
    assert redact_string("reuse of gnubok_rt_abc-DEF_123 detected") == "reuse of [REDACTED_API_KEY] detected"
    assert redact_string("connector gnubok_ck_live_x-y_z rejected") == "connector [REDACTED_API_KEY] rejected"

  def test_leaves_mcp_tool_names_in_the_gnubok_namespace_readable(self) -> None:
    assert redact_string("tool gnubok_get_invoice_pdf failed") == "tool gnubok_get_invoice_pdf failed"
    assert redact_string("tool gnubok_set_voucher_note failed") == "tool gnubok_set_voucher_note failed"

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


class TestRedactRequestPath:
  def test_replaces_an_org_number_in_the_query_string_and_only_its_value(self) -> None:
    # A sole trader's org number is the owner's personnummer (#95).
    assert redact_request_path("/api/company/check-org-number?org_number=8001011234") == f"/api/company/check-org-number?org_number={REDACTED}"
    assert redact_request_path("/api/extensions/ext/tic/lookup?org_number=556012-5790&x=1") == f"/api/extensions/ext/tic/lookup?org_number={REDACTED}&x=1"

  def test_replaces_an_identity_key_whatever_the_value_looks_like(self) -> None:
    # '+' (the over-100 separator) decodes to a space, which the regex misses.
    assert redact_request_path("/x?personnummer=121212%2B1212&pnr=121212+1212") == f"/x?personnummer={REDACTED}&pnr={REDACTED}"
    assert redact_request_path("/x?token=abc") == f"/x?token={REDACTED}"

  def test_redacts_a_personnummer_under_any_other_key_and_emails_in_place(self) -> None:
    assert redact_request_path("/x?q=19800101-1234&page=2") == f"/x?q={REDACTED}&page=2"
    assert redact_request_path("/x?email=anna%40example.com") == "/x?email=[REDACTED_EMAIL]"

  def test_leaves_a_path_without_personal_data_as_it_was(self) -> None:
    assert redact_request_path("/api/invoices/57484518-3409-4b29-9d23-5d22f08bda63") == "/api/invoices/57484518-3409-4b29-9d23-5d22f08bda63"
    assert redact_request_path("/api/reports/vat?period=2026-09&page=2") == "/api/reports/vat?period=2026-09&page=2"
    assert redact_request_path("/x?") == "/x"
    assert redact_request_path("/x?flag") == "/x?flag"

  def test_redacts_a_personnummer_in_the_pathname_itself(self) -> None:
    assert redact_request_path("/api/thing/800101-1234") == REDACTED


class TestRedactedError:
  def test_is_an_error_instance_with_the_message_and_stack_redacted(self) -> None:
    out = redacted_error(_raised(TypeError("no company for 8001011234")))
    assert isinstance(out, Exception)
    assert out.name == "TypeError"
    assert out.message == REDACTED
    assert out.stack == REDACTED

  def test_keeps_a_clean_error_readable_and_wraps_a_thrown_non_error(self) -> None:
    out = redacted_error(_raised(Exception("clean failure")))
    assert out.message == "clean failure"
    assert "at " in out.stack
    assert redacted_error("boom").message == "boom"

  def test_keeps_a_code_the_exception_class_declares(self) -> None:
    # The TS reads err.code, any property: Fortknox errors carry code as a class attribute.
    out = redacted_error(_raised(FilingIdentityError()))
    assert out.code == "FILING_IDENTITY_REFUSED"
    assert describe_thrown(FilingIdentityError())["code"] == "FILING_IDENTITY_REFUSED"

  def test_rebuilds_redacts_serialized_error_with_its_name_message_stack_and_code(self) -> None:
    # Regression (PostHog error tracking, "Error: [object Object]"): the logger hands the sink redact()'s serialized
    # Error, a plain object, and the adapter stringified it.
    thrown = _raised(Exception('Database operation "commit_entry" failed: X'))
    thrown.name = "BookkeepingDatabaseError"  # type: ignore[attr-defined]
    thrown.code = "BANK_BOOKING_SETTLEMENT_CHANGED"  # type: ignore[attr-defined]
    serialized = redact(thrown)
    out = redacted_error(serialized)

    assert isinstance(out, Exception)
    assert "[object Object]" not in out.message
    assert out.name == "BookkeepingDatabaseError"
    assert out.message == 'Database operation "commit_entry" failed: X'
    assert out.code == "BANK_BOOKING_SETTLEMENT_CHANGED"
    # The frames are the ones that threw, not redacted_error's own.
    assert out.stack == redact_string(serialized["stack"])

  def test_names_a_postgrest_shaped_object_and_carries_its_code_never_its_details(self) -> None:
    out = redacted_error(
      {
        "message": 'null value in column "name" violates not-null constraint',
        "code": "23502",
        "details": "Failing row contains (Anna Andersson, Storgatan 1).",
        "hint": None,
      }
    )
    assert out.name == "PostgrestError"
    assert out.message == 'null value in column "name" violates not-null constraint'
    assert out.code == "23502"
    assert "Anna" not in f"{out.message}{out.stack}{out.code}"

  def test_reads_the_message_of_gotrue_and_google_style_error_bodies(self) -> None:
    gotrue = redacted_error({"code": "over_email_send_rate_limit", "msg": "Email rate limit exceeded"})
    assert gotrue.name == "AuthError"
    assert gotrue.message == "Email rate limit exceeded"

    oauth = redacted_error({"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
    assert oauth.name == "AuthError"
    assert oauth.message == "Token has been expired or revoked."

    assert redacted_error({"error": {"code": 403, "message": "Insufficient Permission"}}).message == "Insufficient Permission"

  def test_names_only_the_keys_of_an_object_with_no_message_never_its_values(self) -> None:
    out = redacted_error({"amount": 1250, "counterparty": "Anna Andersson"})
    assert out.message == "Non-Error object captured (keys: amount, counterparty)"
    assert "Anna" not in out.stack

  def test_redacts_pii_in_an_object_message_and_code(self) -> None:
    out = redacted_error({"message": "no company for 800101-1234", "code": "gnubok_sk_live_abc"})
    assert out.message == REDACTED
    assert out.code == "[REDACTED_API_KEY]"
    assert redacted_error({"message": "mail to a@b.se bounced"}).message == "mail to [REDACTED_EMAIL] bounced"

  def test_gives_a_stackless_value_a_header_only_stack_not_redacted_error_frames(self) -> None:
    out = redacted_error({"message": "canceling statement due to statement timeout", "code": "57014"})
    assert out.stack == "Error: canceling statement due to statement timeout"
    assert "at " not in out.stack

  def test_describes_primitives_other_than_strings(self) -> None:
    from api.common.js_error import UNDEFINED

    assert redacted_error(UNDEFINED).message == "Non-Error value captured: undefined"
    assert redacted_error(None).message == "Non-Error value captured: null"
    assert redacted_error(42).message == "Non-Error value captured: 42"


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

  @pytest.mark.asyncio
  async def test_gives_up_on_an_adapter_that_does_not_answer_inside_the_timeout_whatever_the_adapter_does_with_it(self) -> None:
    # The PostHog adapter ignores the timeout it is handed: its client retries for most of a minute.
    class HangingSink:
      name = "hanging"

      def capture_exception(self, error: Any, context: Any) -> None:
        pass

      def capture_message(self, message: str, level: Any, context: Any) -> None:
        pass

      async def flush(self, timeout_ms: int | None = None) -> bool:
        await asyncio.Event().wait()
        return True

    register_observability_sink(HangingSink())
    started = time.monotonic()
    assert await flush_observability(50) is False
    assert time.monotonic() - started < 1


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
