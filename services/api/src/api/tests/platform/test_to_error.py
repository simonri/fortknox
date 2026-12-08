"""Port of src/lib/errors/__tests__/to-error.test.ts.

A raised non-exception used to reach the log line and the error tracker as "Error: [object Object]" (error_response
wrapped it as a string): to_error keeps what failed.
"""

import json
from typing import Any

import pytest
import structlog
from api.common.errors import error_response
from api.common.js_error import UNDEFINED, error_name, own_props
from api.common.observability.redact import error_stack, redacted_error
from api.common.observability.sink import ObservabilityContext, ObservabilityLevel, register_observability_sink, reset_observability_sink
from api.common.to_error import to_error

POSTGREST_TIMEOUT = {"message": "canceling statement due to statement timeout", "code": "57014", "details": None, "hint": None}


class TestToError:
  def test_returns_an_error_unchanged(self) -> None:
    err = TypeError("boom")
    assert to_error(err) is err

  def test_keeps_a_postgrest_error_bodys_message_name_and_sqlstate(self) -> None:
    err = to_error(POSTGREST_TIMEOUT)
    assert isinstance(err, Exception)
    assert str(err) == "canceling statement due to statement timeout"
    assert error_name(err) == "PostgrestError"
    assert err.code == "57014"  # type: ignore[attr-defined]
    assert "[object Object]" not in str(err)

  def test_leaves_postgrest_details_out_they_echo_row_values(self) -> None:
    err = to_error(
      {
        "message": 'new row for relation "x" violates check constraint "x_amount_check"',
        "code": "23514",
        "details": "Failing row contains (Anna Andersson, 1250.00)",
        "hint": None,
      }
    )
    assert "Anna Andersson" not in json.dumps({**own_props(err), "message": str(err), "stack": error_stack(err)})

  def test_reads_gotrue_and_nested_provider_shapes(self) -> None:
    assert str(to_error({"code": "over_email_send_rate_limit", "msg": "Email rate limit exceeded"})) == "Email rate limit exceeded"
    assert str(to_error({"error": {"message": "Overloaded"}})) == "Overloaded"

  def test_names_only_the_keys_of_an_object_without_a_message(self) -> None:
    assert str(to_error({"amount": 1250, "counterparty": "Anna Andersson"})) == "Non-Error object captured (keys: amount, counterparty)"

  def test_takes_a_string_as_its_message_and_says_what_any_other_value_was(self) -> None:
    assert str(to_error("boom")) == "boom"
    assert str(to_error(UNDEFINED)) == "Non-Error value captured: undefined"

  def test_starts_the_stack_with_the_real_name_and_message(self) -> None:
    err = to_error(POSTGREST_TIMEOUT)
    stack = error_stack(err)
    assert stack.split("\n")[0] == "PostgrestError: canceling statement due to statement timeout"
    assert "to_error" not in stack


class _Sink:
  def __init__(self) -> None:
    self.captured: list[Any] = []

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None:
    self.captured.append(error)

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    pass

  async def flush(self, timeout_ms: int | None = None) -> bool:
    return True


@pytest.fixture
def sink():
  fake = _Sink()
  register_observability_sink(fake)
  yield fake
  reset_observability_sink()


class TestErrorResponseReachesErrorTrackingWithItsMessage:
  def test_an_unidentified_failure_logs_the_real_message_and_code(self, sink: _Sink) -> None:
    res = error_response(
      {"message": "column x does not exist", "code": "42703", "details": None, "hint": None},
      structlog.get_logger("test"),
      request_id="req-1",
    )
    assert res.status_code == 500
    assert len(sink.captured) == 1
    sent = redacted_error(sink.captured[0])
    assert sent.message == "column x does not exist"
    assert sent.name == "PostgrestError"
    assert sent.code == "42703"

  def test_a_classified_failure_logged_at_error_level_keeps_its_message_too(self, sink: _Sink) -> None:
    res = error_response(POSTGREST_TIMEOUT, structlog.get_logger("test"), request_id="req-1")
    assert res.status_code >= 500
    assert len(sink.captured) == 1
    assert redacted_error(sink.captured[0]).message == "canceling statement due to statement timeout"
