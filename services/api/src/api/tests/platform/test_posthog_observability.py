"""Port of src/lib/analytics/__tests__/posthog-observability.test.ts: the PostHog sink sends a logged error as a real
exception with its own name and message, never one merged "[object Object]" issue."""

from collections.abc import Iterator
from typing import Any

import pytest
from api.ai.call_limit import AiCallTimeoutError
from api.ai.meter import AiSwitchedOffError
from api.common.analytics import posthog_observability
from api.common.logger import create_logger
from api.common.observability.redact import redact
from api.common.observability.sink import register_observability_sink, reset_observability_sink
from api.tests.platform.test_analytics_server import FakePostHog


@pytest.fixture
def posthog(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakePostHog]:
  fake = FakePostHog()
  monkeypatch.setattr(posthog_observability, "get_posthog_server", lambda: fake)
  yield fake
  reset_observability_sink()


def thrown(error: Exception) -> Exception:
  """The error as it reaches a logger: raised, so it carries the frames that threw."""
  try:
    raise error
  except Exception as e:
    return e


class TestPostHogSinkCaptureException:
  def test_sends_a_serialized_error_as_a_real_exception_with_its_own_message(self, posthog: FakePostHog) -> None:
    error = Exception("Ledger evidence: canceling statement due to statement timeout")
    error.code = "57014"  # type: ignore[attr-defined]

    posthog_observability.posthog_sink.capture_exception(redact(thrown(error)), {"module": "api/x", "userId": "u1"})

    assert len(posthog.exceptions) == 1
    sent, kwargs = posthog.exceptions[0]
    assert isinstance(sent, Exception)
    assert str(sent) == "Ledger evidence: canceling statement due to statement timeout"
    assert "[object Object]" not in str(sent)
    assert "test_posthog_observability" in sent.stack  # type: ignore[attr-defined]
    assert kwargs["distinct_id"] == "u1"
    assert kwargs["properties"] == {"module": "api/x", "userId": "u1", "error_code": "57014"}

  def test_leaves_error_code_out_when_the_error_has_none(self, posthog: FakePostHog) -> None:
    posthog_observability.posthog_sink.capture_exception(redact(Exception("plain")), {"module": "api/x"})
    sent, kwargs = posthog.exceptions[0]
    assert str(sent) == "plain"
    assert kwargs["properties"] == {"module": "api/x"}

  @pytest.mark.parametrize(
    ("error", "code"),
    [(AiCallTimeoutError("call_limit", 120000), "AI_CALL_TIMEOUT"), (AiSwitchedOffError("co-1"), "AI_SWITCHED_OFF")],
  )
  def test_carries_the_code_of_the_ai_errors(self, posthog: FakePostHog, error: Exception, code: str) -> None:
    # Fortknox: the TS's `readonly code` is an own instance field, so the sink sends it as error_code; the Python
    # classes must set it on the instance too. Both ways in: the logger's serialized copy and the raw exception.
    posthog_observability.posthog_sink.capture_exception(redact(thrown(error)), {"module": "api/ai"})
    posthog_observability.posthog_sink.capture_exception(thrown(error), {"module": "api/ai"})
    assert [kwargs["properties"].get("error_code") for _, kwargs in posthog.exceptions] == [code, code]

  def test_files_an_error_with_no_user_under_one_stable_server_id_not_a_new_person_per_event(self, posthog: FakePostHog) -> None:
    posthog_observability.posthog_sink.capture_exception(redact(Exception("cron failed")), {"module": "cron/x"})
    posthog_observability.posthog_sink.capture_exception(redact(Exception("cron failed")), {"module": "cron/x"})
    assert [kwargs["distinct_id"] for _, kwargs in posthog.exceptions] == ["server", "server"]


class FortnoxApiError(Exception):
  pass


class TestLoggerToSinkToPostHog:
  def test_ships_a_logged_error_under_its_own_name_and_message(self, posthog: FakePostHog) -> None:
    register_observability_sink(posthog_observability.posthog_sink)
    error = FortnoxApiError("Fortnox API error: 401 Unauthorized")

    create_logger("extensions/test").error("failed to import a receipt", error, {"voucher": "A1"})

    assert len(posthog.exceptions) == 1
    sent, kwargs = posthog.exceptions[0]
    assert isinstance(sent, Exception)
    assert type(sent).__name__ == "FortnoxApiError"
    assert sent.name == "FortnoxApiError"  # type: ignore[attr-defined]
    assert str(sent) == "Fortnox API error: 401 Unauthorized"
    properties: dict[str, Any] = kwargs["properties"]
    assert properties["module"] == "extensions/test"
    assert properties["logMessage"] == "failed to import a receipt"
    assert properties["voucher"] == "A1"
