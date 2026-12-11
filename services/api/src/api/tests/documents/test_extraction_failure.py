"""Port of src/lib/documents/inbox-extraction/__tests__/extraction-failure.test.ts: a provider that could not take the
call is the one failure worth reading again by itself; everything else must stay a visible, unretried failure.

The SDK errors are the Python shapes that reach the classifier: AiRequestError (api.ai.errors) with a status, an
Anthropic-shaped error carrying its body, httpx transport failures on the cause chain."""

import errno
import json
from typing import Any

import httpx
import pytest
from api.ai.call_limit import AiCallTimeoutError
from api.ai.errors import AiRequestError
from api.documents.extraction_failure import classify_extraction_error


class APIError(Exception):
  def __init__(self, status: int, message: str, error_type: str | None = None) -> None:
    super().__init__(f"{status} {message}")
    self.status = status
    self.error = {"type": "error", "error": {"type": error_type or "api_error", "message": message}}


class APIUserAbortError(Exception):
  def __init__(self) -> None:
    super().__init__("Request was aborted.")


class ThrottlingException(Exception):
  pass


class Coded(Exception):
  def __init__(self, message: str, **attrs: Any) -> None:
    super().__init__(message)
    for key, value in attrs.items():
      setattr(self, key, value)


def sdk_error(status: int, message: str, error_type: str | None = None) -> APIError:
  return APIError(status, message, error_type)


class TestClassifyExtractionError:
  def test_reads_the_2026_10_26_bedrock_answer_as_the_provider_being_unavailable(self) -> None:
    err = AiRequestError("503 Bedrock is unable to process your request.", 503)
    assert str(err) == "503 Bedrock is unable to process your request."
    assert classify_extraction_error(err) == "provider_unavailable"

  @pytest.mark.parametrize(
    ("status", "message"),
    [(500, "Internal server error"), (502, "Bad gateway"), (529, "Overloaded"), (429, "Too many requests"), (408, "Request timeout")],
  )
  def test_reads_these_http_statuses_as_the_provider_being_unavailable(self, status: int, message: str) -> None:
    assert classify_extraction_error(sdk_error(status, message)) == "provider_unavailable"

  @pytest.mark.parametrize(
    ("status", "message"),
    [
      (400, "messages.0.content.0.pdf: the PDF specified was not valid"),
      (401, "invalid x-api-key"),
      (403, "not authorized to invoke this model"),
      (404, "model not found"),
      (413, "request too large"),
    ],
  )
  def test_reads_these_http_statuses_as_the_document_or_our_setup_never_the_provider(self, status: int, message: str) -> None:
    assert classify_extraction_error(sdk_error(status, message, "invalid_request_error")) == "error"

  def test_lets_the_status_decide_over_a_message_that_sounds_like_an_outage(self) -> None:
    assert classify_extraction_error(sdk_error(400, "Bedrock is unable to process your request.")) == "error"

  def test_reads_a_dropped_connection_with_or_without_a_status_as_unavailable(self) -> None:
    reset = ConnectionResetError(errno.ECONNRESET, "read ECONNRESET")
    connection = AiRequestError("AI request failed: Connection error.")
    connection.__cause__ = reset
    assert classify_extraction_error(connection) == "provider_unavailable"
    transport = AiRequestError("AI request failed: boom")
    transport.__cause__ = httpx.ConnectError("[Errno 111] Connection refused")
    assert classify_extraction_error(transport) == "provider_unavailable"
    assert classify_extraction_error(Coded("socket closed", code="UND_ERR_SOCKET")) == "provider_unavailable"

  def test_reads_an_overloaded_or_throttled_body_as_unavailable(self) -> None:
    assert classify_extraction_error({"error": {"error": {"type": "overloaded_error"}}}) == "provider_unavailable"
    assert classify_extraction_error(ThrottlingException("Rate exceeded")) == "provider_unavailable"
    assert classify_extraction_error(Exception("throttled")) == "provider_unavailable"

  def test_reads_the_openai_compatible_backend_the_same_way(self) -> None:
    call_error = Coded("Service Unavailable", name="AI_APICallError", statusCode=503)
    assert classify_extraction_error(call_error) == "provider_unavailable"
    retry_error = Coded("Failed after 3 attempts.", name="AI_RetryError", lastError=call_error)
    assert classify_extraction_error(retry_error) == "provider_unavailable"
    bad_request = Coded("Bad Request", name="AI_APICallError", statusCode=400)
    assert classify_extraction_error(Coded("Failed", lastError=bad_request)) == "error"

  def test_reads_the_reading_deadline_as_unavailable_whatever_the_abort_threw(self) -> None:
    assert classify_extraction_error(APIUserAbortError(), deadline_reached=True) == "provider_unavailable"
    # Without the deadline an abort is not a provider signal.
    assert classify_extraction_error(APIUserAbortError()) == "error"

  def test_reads_a_call_our_own_time_limit_ended_as_unavailable(self) -> None:
    assert classify_extraction_error(AiCallTimeoutError("call_limit", 120_000, APIUserAbortError())) == "provider_unavailable"
    assert classify_extraction_error(AiCallTimeoutError("run_deadline", 40_000)) == "provider_unavailable"

  def test_reads_a_parse_schema_or_configuration_failure_as_an_error(self) -> None:
    with pytest.raises(json.JSONDecodeError) as parse:
      json.loads("<html>")
    assert classify_extraction_error(parse.value) == "error"
    assert classify_extraction_error(Exception('No AI model configured for tier "extraction"')) == "error"
    assert classify_extraction_error(Exception('Model answered without the forced tool "x"')) == "error"
    assert classify_extraction_error("a string") == "error"
    assert classify_extraction_error(None) == "error"

  def test_stops_on_a_cause_chain_that_loops(self) -> None:
    a: dict[str, Any] = {"message": "a"}
    b: dict[str, Any] = {"message": "b", "cause": a}
    a["cause"] = b
    assert classify_extraction_error(a) == "error"
