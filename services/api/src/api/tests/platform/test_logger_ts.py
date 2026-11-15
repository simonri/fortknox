"""Accounted's src/lib/__tests__/logger.test.ts and logger-sink.test.ts against api.common.logger (same scenarios,
same expected values). A TS `new Error(m)` with own props is `error_with(m, **props)`; the console is `_emit`."""

import json
from typing import Any

import pytest
from api.common import logger as logger_module
from api.common.js_error import error_with
from api.common.logger import create_logger, create_test_logger
from api.common.observability.sink import ObservabilityContext, ObservabilityLevel, register_observability_sink, reset_observability_sink
from api.settings import Environment, settings

UUID = "57484518-3409-4b29-9d23-5d22f08bda63"

# ── logger.test.ts ──────────────────────────────────────────────────────────────────────────────────────────


class TestLogger:
  def test_emits_records_with_module_msg_level_ts(self) -> None:
    sink: list[dict[str, Any]] = []
    create_test_logger("test/module", sink).info("hello")
    assert len(sink) == 1
    assert sink[0]["level"] == "info" and sink[0]["module"] == "test/module" and sink[0]["msg"] == "hello"
    assert isinstance(sink[0]["ts"], str)

  def test_merges_base_context_into_every_record(self) -> None:
    sink: list[dict[str, Any]] = []
    create_test_logger("m", sink, {"requestId": "req_1"}).info("hi")
    assert sink[0]["requestId"] == "req_1"

  def test_child_returns_a_logger_that_merges_extra_context(self) -> None:
    sink: list[dict[str, Any]] = []
    child = create_test_logger("m", sink, {"requestId": "req_1"}).child({"companyId": "co_1", "userId": "u_1"})
    child.warn("oops")
    assert {k: sink[0][k] for k in ("requestId", "companyId", "userId")} == {"requestId": "req_1", "companyId": "co_1", "userId": "u_1"}

  def test_treats_error_args_as_the_err_field_with_name_message_code(self) -> None:
    sink: list[dict[str, Any]] = []
    create_test_logger("m", sink).error("insert failed", error_with("boom", code="23505"))
    err = sink[0]["err"]
    assert (err["name"], err["message"], err["code"]) == ("Error", "boom", "23505")

  def test_merges_plain_object_args_into_context(self) -> None:
    sink: list[dict[str, Any]] = []
    create_test_logger("m", sink).info("done", {"durationMs": 42, "status": 200})
    assert sink[0]["durationMs"] == 42 and sink[0]["status"] == 200

  def test_redacts_sensitive_keys_recursively(self) -> None:
    sink: list[dict[str, Any]] = []
    create_test_logger("m", sink).info(
      "login",
      {"user": "alice", "headers": {"authorization": "Bearer secret", "cookie": "sess=xxx"}, "payload": {"password": "hunter2", "token": "tok"}},
    )
    rec = sink[0]
    assert rec["headers"]["authorization"] == "[REDACTED]"
    assert rec["headers"]["cookie"] == "[REDACTED]"
    assert rec["payload"]["password"] == "[REDACTED]"
    assert rec["payload"]["token"] == "[REDACTED]"
    assert rec["user"] == "alice"

  def test_redacts_personnummer_shaped_strings_while_preserving_uuids(self) -> None:
    sink: list[dict[str, Any]] = []
    create_test_logger("m", sink).info("processing for 800101-1234", {"uuid": UUID})
    assert sink[0]["msg"] == "[REDACTED]"
    assert sink[0]["uuid"] == UUID

  def test_routes_non_object_non_error_args_into_details(self) -> None:
    sink: list[dict[str, Any]] = []
    create_test_logger("m", sink).warn("legacy", "string arg", 42)
    assert sink[0]["details"] == ["string arg", 42]


# ── logger-sink.test.ts ─────────────────────────────────────────────────────────────────────────────────────


class RecordingSink:
  name = "test"

  def __init__(self) -> None:
    self.events: list[dict[str, Any]] = []

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None:
    self.events.append({"kind": "exception", "error": error, "context": context})

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    self.events.append({"kind": "message", "message": message, "level": level, "context": context})

  async def flush(self, timeout_ms: int | None = None) -> bool:
    return True


class BrokenSink:
  name = "broken"

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None:
    raise RuntimeError("provider down")

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    raise RuntimeError("provider down")

  async def flush(self, timeout_ms: int | None = None) -> bool:
    return False


@pytest.fixture
def events():
  sink = RecordingSink()
  register_observability_sink(sink)
  yield sink.events
  reset_observability_sink()


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """The records the logger writes to stdout, after the production stack policy (vi.spyOn(console.*))."""
  lines: list[dict[str, Any]] = []
  original = logger_module.strip_error_stacks

  def emit(record: dict[str, Any]) -> None:
    lines.append(original(record) if settings.ENV == Environment.production else record)

  monkeypatch.setattr(logger_module, "_emit", emit)
  return lines


def dumped(value: Any) -> str:
  return json.dumps(value, default=str, ensure_ascii=False)


class TestLoggerSink:
  def test_forwards_every_error_record_with_its_bound_context(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    log = create_logger("test/module", {"requestId": "req_1"}).child({"companyId": "co_1"})
    log.error("could not save entry", error_with("insert failed", code="23505"), {"operation": "journal.commit"})
    assert len(events) == 1
    assert events[0]["kind"] == "exception"
    err = events[0]["error"]
    assert (err["name"], err["message"], err["code"]) == ("Error", "insert failed", "23505")
    ctx = events[0]["context"]
    assert {k: ctx[k] for k in ("module", "logLevel", "logMessage", "requestId", "companyId", "operation")} == {
      "module": "test/module",
      "logLevel": "error",
      "logMessage": "could not save entry",
      "requestId": "req_1",
      "companyId": "co_1",
      "operation": "journal.commit",
    }

  def test_forwards_an_error_record_with_no_error_object_as_a_message(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    create_logger("m").error("something went wrong", {"status": 500})
    assert len(events) == 1
    assert events[0]["kind"] == "message"
    assert events[0]["message"] == "something went wrong"
    assert events[0]["level"] == "error"
    assert events[0]["context"]["status"] == 500

  def test_forwards_alert_flagged_info_warn_at_their_own_severity_not_as_error(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    log = create_logger("m")
    log.warn("tax table stale", {"alert": True})
    log.info("backup finished late", {"alert": True})
    assert [(e["kind"], e["level"]) for e in events] == [("message", "warning"), ("message", "info")]

  def test_does_not_forward_plain_info_warn_records(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    log = create_logger("m")
    log.info("routine")
    log.warn("mildly odd")
    assert events == []

  def test_forwards_info_warn_records_flagged_alert_true(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    create_logger("m").warn("year-end omföring skipped", {"alert": True, "companyId": "co_1"})
    assert len(events) == 1
    ctx = events[0]["context"]
    assert (ctx["alert"], ctx["logLevel"], ctx["companyId"]) == (True, "warn", "co_1")

  def test_honours_alert_true_bound_on_a_child_logger(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    create_logger("m").child({"alert": True}).info("this must page someone")
    assert len(events) == 1
    assert events[0]["context"]["alert"] is True

  def test_strips_a_personnummer_from_the_message_before_the_sink_sees_it(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    create_logger("m").error("could not match payment for 800101-1234")
    assert len(events) == 1
    assert events[0]["message"] == "[REDACTED]"
    assert events[0]["context"]["logMessage"] == "[REDACTED]"
    assert "800101-1234" not in dumped(events[0])

  def test_strips_a_personnummer_from_context_values_and_from_the_error_message(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    create_logger("m").error(
      "rot/rut lookup failed", error_with("no customer with 19800101-1234"), {"note": "belongs to 800101-1234", "companyId": UUID}
    )
    assert events[0]["context"]["note"] == "[REDACTED]"
    assert events[0]["error"]["message"] == "[REDACTED]"
    assert events[0]["context"]["companyId"] == UUID
    assert "800101-1234" not in dumped(events[0])

  def test_strips_denylisted_keys_however_deeply_nested_before_the_sink_sees_them(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    create_logger("m").error(
      "provider call failed",
      {
        "user": "alice",
        "personnummer": "800101-1234",
        "iban": "SE4550000000058398257466",
        "headers": {"authorization": "Bearer super-secret", "cookie": "sess=abc"},
        "body": {"credentials": {"password": "hunter2", "api_key": "gnubok_sk_live_xyz"}},
      },
    )
    ctx = events[0]["context"]
    assert ctx["personnummer"] == "[REDACTED]"
    assert ctx["iban"] == "[REDACTED]"
    assert ctx["headers"]["authorization"] == "[REDACTED]"
    assert ctx["headers"]["cookie"] == "[REDACTED]"
    assert ctx["body"]["credentials"] == "[REDACTED]"
    assert ctx["user"] == "alice"
    serialized = dumped(events[0])
    for secret in ("super-secret", "hunter2", "gnubok_sk_live_xyz", "SE4550000000058398257466"):
      assert secret not in serialized

  def test_redacts_pii_carried_in_trailing_details_args(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    create_logger("m").error("legacy call", "customer 800101-1234 not found", 42)
    assert events[0]["context"]["details"] == ["[REDACTED]", 42]

  def test_scrubs_api_keys_emails_and_ibans_from_free_text_messages(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    create_logger("m").error("key gnubok_sk_live_secret1 for anna@example.com failed on SE4550000000058398257466")
    assert events[0]["message"] == "key [REDACTED_API_KEY] for [REDACTED_EMAIL] failed on [REDACTED_IBAN]"
    serialized = dumped(events[0])
    for secret in ("gnubok_sk_live_secret1", "anna@example.com", "SE4550000000058398257466"):
      assert secret not in serialized

  def test_in_production_the_sink_receives_a_stack_while_the_stdout_line_drops_it(
    self, events: list[dict[str, Any]], console: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    try:
      raise RuntimeError("clean failure")
    except RuntimeError as e:
      create_logger("m").error("insert failed", e)
    sink_err = events[0]["error"]
    assert isinstance(sink_err["stack"], str)
    assert "clean failure" in sink_err["stack"]
    (line,) = console
    assert line["err"]["message"] == "clean failure"
    assert "stack" not in line["err"]

  def test_the_stack_reaching_the_sink_in_production_is_redacted(
    self, events: list[dict[str, Any]], console: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    try:
      raise RuntimeError("no customer with 800101-1234")
    except RuntimeError as e:
      create_logger("m").error("lookup failed", e)
    sink_err = events[0]["error"]
    assert sink_err["message"] == "[REDACTED]"
    assert sink_err["stack"] == "[REDACTED]"
    assert "800101-1234" not in dumped(events[0])

  def test_keeps_logging_when_the_sink_throws(self, console: list[Any]) -> None:
    register_observability_sink(BrokenSink())
    try:
      create_logger("m").error("still works", error_with("boom"))
    finally:
      reset_observability_sink()
    assert len(console) == 1

  def test_is_inert_when_no_provider_is_registered(self, events: list[dict[str, Any]], console: list[Any]) -> None:
    reset_observability_sink()
    create_logger("m").error("no sink installed", error_with("boom"))
    assert events == []
