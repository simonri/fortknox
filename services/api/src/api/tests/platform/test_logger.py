"""api.common.logger: the record builder, the sink bridge and the structlog processor.

Accounted's own logger tests (src/lib/__tests__/logger.test.ts, logger-sink.test.ts) belong to chunk auth.api.01 and
are ported there; these pin what this chunk's port adds: forwarding happens even when console output is suppressed,
stdout drops stacks in production only, and direct structlog calls get the same redaction and forwarding.
"""

from typing import Any

import pytest
from api.common import logger as logger_module
from api.common.js_error import error_with
from api.common.logger import create_logger, create_test_logger, observability_processor, strip_error_stacks
from api.common.observability.sink import ObservabilityContext, ObservabilityLevel, register_observability_sink, reset_observability_sink
from api.settings import Environment, settings


class FakeSink:
  name = "fake"

  def __init__(self) -> None:
    self.events: list[dict[str, Any]] = []

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None:
    self.events.append({"kind": "exception", "error": error, "context": context})

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    self.events.append({"kind": "message", "message": message, "level": level, "context": context})

  async def flush(self, timeout_ms: int | None = None) -> bool:
    return True


@pytest.fixture
def sink():
  fake = FakeSink()
  register_observability_sink(fake)
  yield fake
  reset_observability_sink()


class TestRecords:
  def test_builds_the_ts_record_shape(self) -> None:
    records: list[dict[str, Any]] = []
    log = create_test_logger("test/module", records, {"requestId": "req_1"}).child({"companyId": "co_1"})
    log.error("insert failed", error_with("boom", code="23505"), {"durationMs": 42, "password": "x"}, "extra", 7)
    record = records[0]
    assert record["level"] == "error" and record["module"] == "test/module" and record["msg"] == "insert failed"
    assert record["requestId"] == "req_1" and record["companyId"] == "co_1" and record["durationMs"] == 42
    assert record["password"] == "[REDACTED]"
    assert record["err"]["name"] == "Error" and record["err"]["message"] == "boom" and record["err"]["code"] == "23505"
    assert record["details"] == ["extra", 7]
    assert isinstance(record["ts"], str) and record["ts"].endswith("Z")

  def test_strips_stacks_from_serialized_errors_only(self) -> None:
    record = {"err": {"name": "Error", "message": "m", "stack": "Error: m"}, "note": {"stack": "kept: not an error"}}
    assert strip_error_stacks(record) == {"err": {"name": "Error", "message": "m"}, "note": {"stack": "kept: not an error"}}


class TestSinkBridge:
  def test_forwards_error_records_with_the_bound_context(self, sink: FakeSink) -> None:
    create_logger("test/module", {"requestId": "req_1"}).error(
      "could not save entry", error_with("insert failed", code="23505"), {"operation": "journal.commit"}
    )
    (event,) = sink.events
    assert event["kind"] == "exception"
    assert event["error"]["code"] == "23505"
    assert event["context"]["logLevel"] == "error" and event["context"]["requestId"] == "req_1"

  def test_an_alert_reaches_the_sink_even_when_the_console_is_suppressed(self, sink: FakeSink, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.testing)
    emitted: list[Any] = []
    monkeypatch.setattr(logger_module, "_emit", emitted.append)
    log = create_logger("m")
    log.warn("quiet")
    log.warn("page someone", {"alert": True})
    assert emitted == []
    assert [(e["message"], e["level"]) for e in sink.events] == [("page someone", "warning")]

  def test_production_stdout_drops_the_stack(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    calls: list[tuple[int, str, dict[str, Any]]] = []

    class Recording:
      def log(self, level: int, event: str, **fields: Any) -> None:
        calls.append((level, event, fields))

    monkeypatch.setattr(logger_module.structlog, "get_logger", lambda name: Recording())
    try:
      raise RuntimeError("boom")
    except RuntimeError as e:
      create_logger("m").error("failed", e)
    ((level, event, fields),) = calls
    assert level == 40 and event == "failed"
    assert "stack" not in fields["err"]


class TestStructlogProcessor:
  def test_redacts_direct_structlog_fields_and_forwards_errors(self, sink: FakeSink) -> None:
    event = observability_processor(
      None, "error", {"event": "sent to anna@example.com", "level": "error", "logger": "mail", "token": "abc", "to": "anna@example.com"}
    )
    assert event["event"] == "sent to [REDACTED_EMAIL]"
    assert event["token"] == "[REDACTED]"
    assert event["to"] == "[REDACTED_EMAIL]"
    (forwarded,) = sink.events
    assert forwarded["kind"] == "message" and forwarded["level"] == "error"
    assert forwarded["context"]["module"] == "mail" and forwarded["context"]["to"] == "[REDACTED_EMAIL]"

  def test_info_without_alert_is_not_forwarded(self, sink: FakeSink) -> None:
    observability_processor(None, "info", {"event": "ok", "level": "info"})
    assert sink.events == []

  def test_an_exception_rides_as_an_exception(self, sink: FakeSink) -> None:
    try:
      raise ValueError("bad 800101-1234")
    except ValueError as e:
      observability_processor(None, "error", {"event": "failed", "level": "error", "exc_info": e})
    (forwarded,) = sink.events
    assert forwarded["kind"] == "exception"
    assert forwarded["error"]["message"] == "[REDACTED]"

  def test_records_from_create_logger_pass_through_untouched(self, sink: FakeSink) -> None:
    event = {"event": "x", "level": "error", "_fortknox_record": True, "token": "already handled"}
    assert observability_processor(None, "error", event) == {"event": "x", "level": "error", "token": "already handled"}
    assert sink.events == []
