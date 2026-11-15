"""Port of src/lib/__tests__/cron-reporting.test.ts: cron failure reporting (src/lib/auth/cron.ts).

needs_stub: the subject is auth's (auth.api.02), stubbed in api.auth.service (report_cron_failure,
report_cron_success, should_report_cron_failure, reset_cron_reporting_state, verify_cron_secret; the value
CRON_REPORT_THROTTLE_MS is copied). Events are captured with platform's observability sink (api.common.observability,
ported), as Accounted's test registered a capturing sink. verifyCronSecret took a Request and read process.env
CRON_SECRET; the stub takes the Authorization header and the path, and the cases set FORTKNOX_CRON_SECRET (an extra
setting) through monkeypatch. Expected values are kept.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from api.auth.service import (
  CRON_REPORT_THROTTLE_MS,
  report_cron_failure,
  report_cron_success,
  reset_cron_reporting_state,
  should_report_cron_failure,
  verify_cron_secret,
)
from api.common.observability.sink import register_observability_sink, reset_observability_sink
from api.settings import settings

pytestmark = pytest.mark.needs_stub("api.auth.service.report_cron_failure")


@dataclass
class Captured:
  kind: str
  context: dict[str, Any]
  error: Any = None
  message: str | None = None
  level: str | None = None


@dataclass
class CapturingSink:
  events: list[Captured] = field(default_factory=list)
  name: str = "test"

  def capture_exception(self, error: Any, context: dict[str, Any]) -> None:
    self.events.append(Captured("exception", dict(context), error=error))

  def capture_message(self, message: str, level: str, context: dict[str, Any]) -> None:
    self.events.append(Captured("message", dict(context), message=message, level=level))

  async def flush(self, timeout_ms: int | None = None) -> bool:
    return True


@pytest.fixture
def events() -> Iterator[list[Captured]]:
  sink = CapturingSink()
  reset_cron_reporting_state()
  register_observability_sink(sink)
  yield sink.events
  reset_observability_sink()
  reset_cron_reporting_state()


class TestShouldReportCronFailure:
  def test_reports_the_first_failure_by_default(self) -> None:
    assert should_report_cron_failure(consecutive_failures=1, last_report_at=None) is True

  def test_waits_for_the_threshold_when_one_is_given(self) -> None:
    assert should_report_cron_failure(consecutive_failures=2, last_report_at=None, threshold=3) is False
    assert should_report_cron_failure(consecutive_failures=3, last_report_at=None, threshold=3) is True

  def test_throttles_repeats_inside_the_window_and_allows_them_after_it(self) -> None:
    now = 1_000_000_000
    assert should_report_cron_failure(consecutive_failures=5, last_report_at=now - 1000, now=now) is False
    assert should_report_cron_failure(consecutive_failures=5, last_report_at=now - CRON_REPORT_THROTTLE_MS - 1, now=now) is True


class TestReportCronFailure:
  def test_sends_a_message_event_with_cron_context_when_there_is_no_error_object(self, events: list[Captured]) -> None:
    report_cron_failure("cron.invoice-reminders", status=500, reason="timeout")
    assert len(events) == 1
    assert (events[0].kind, events[0].level) == ("message", "error")
    expected = {
      "cron": True,
      "alert": True,
      "operation": "cron.invoice-reminders",
      "cronKind": "run",
      "status": 500,
      "reason": "timeout",
      "consecutiveFailures": 1,
    }
    assert {k: events[0].context.get(k) for k in expected} == expected

  def test_sends_an_exception_event_when_an_error_is_supplied(self, events: list[Captured]) -> None:
    report_cron_failure("cron.documents-verify", error=RuntimeError("storage unreachable"), items_total=10, items_failed=4)
    assert events[0].kind == "exception"
    assert "storage unreachable" in str(events[0].error)
    assert (events[0].context.get("itemsTotal"), events[0].context.get("itemsFailed")) == (10, 4)

  def test_throttles_a_storm_of_failures_from_one_operation_into_a_single_event(self, events: list[Captured]) -> None:
    for _ in range(500):
      report_cron_failure("cron.accruals", kind="item", reason="boom")
    assert len(events) == 1

  def test_keeps_different_operations_and_kinds_on_separate_throttles(self, events: list[Captured]) -> None:
    report_cron_failure("cron.a", kind="run")
    report_cron_failure("cron.a", kind="auth")
    report_cron_failure("cron.b", kind="run")
    assert len(events) == 3

  def test_reports_again_once_the_throttle_window_has_passed_with_a_growing_streak(self, events: list[Captured]) -> None:
    t0 = 1_000_000_000
    report_cron_failure("cron.a", now=t0)
    report_cron_failure("cron.a", now=t0 + 1000)
    report_cron_failure("cron.a", now=t0 + CRON_REPORT_THROTTLE_MS + 1)
    assert len(events) == 2
    assert [e.context["consecutiveFailures"] for e in events] == [1, 3]

  def test_report_cron_success_clears_the_streak_so_the_next_outage_reports_fresh(self, events: list[Captured]) -> None:
    t0 = 1_000_000_000
    report_cron_failure("cron.a", now=t0)
    report_cron_success("cron.a")
    report_cron_failure("cron.a", now=t0 + 1000)
    assert len(events) == 2
    assert events[1].context["consecutiveFailures"] == 1

  def test_evicts_only_the_oldest_tracked_key_at_capacity(self, events: list[Captured]) -> None:
    t0 = 1_000_000_000
    # Fill the map to MAX_TRACKED_CRON_KEYS (200).
    for i in range(200):
      report_cron_failure(f"cron.op-{i}", now=t0)
    events.clear()
    # A new key at capacity evicts the single oldest entry (cron.op-0).
    report_cron_failure("cron.new", now=t0 + 1)
    assert len(events) == 1
    # cron.op-199's throttle survived.
    report_cron_failure("cron.op-199", now=t0 + 2)
    assert len(events) == 1
    # cron.op-0 was evicted: its next failure reports from a fresh streak.
    report_cron_failure("cron.op-0", now=t0 + 3)
    assert len(events) == 2
    assert (events[1].context["operation"], events[1].context["consecutiveFailures"]) == ("cron.op-0", 1)

  def test_redacts_pii_in_the_supplied_context_before_it_reaches_the_sink(self, events: list[Captured]) -> None:
    report_cron_failure("cron.salary", context={"note": "employee 800101-1234 skipped", "token": "abc123"})
    assert (events[0].context["note"], events[0].context["token"]) == ("[REDACTED]", "[REDACTED]")

  def test_never_raises_even_when_the_sink_is_broken(self, events: list[Captured]) -> None:
    class Broken:
      name = "broken"

      def capture_exception(self, error: Any, context: dict[str, Any]) -> None:
        raise RuntimeError("provider down")

      def capture_message(self, message: str, level: str, context: dict[str, Any]) -> None:
        raise RuntimeError("provider down")

      async def flush(self, timeout_ms: int | None = None) -> bool:
        return False

    register_observability_sink(Broken())
    report_cron_failure("cron.a")


PATH = "/api/invoices/recurring/cron"


class TestVerifyCronSecretReporting:
  @pytest.fixture(autouse=True)
  def _secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CRON_SECRET", "correct-secret", raising=False)

  def test_reports_a_missing_cron_secret(self, events: list[Captured], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CRON_SECRET", "", raising=False)
    result = verify_cron_secret("Bearer whatever", PATH)
    assert result is not None and result.status_code == 401
    assert len(events) == 1
    expected = {"cron": True, "alert": True, "cronKind": "auth", "status": 401, "reason": "secret_not_configured", "operation": PATH}
    assert {k: events[0].context.get(k) for k in expected} == expected

  def test_reports_a_token_mismatch(self, events: list[Captured]) -> None:
    result = verify_cron_secret("Bearer stale-secret", PATH)
    assert result is not None and result.status_code == 401
    assert events[0].context["reason"] == "token_mismatch"

  def test_reports_a_missing_authorization_header(self, events: list[Captured]) -> None:
    verify_cron_secret(None, PATH)
    assert events[0].context["reason"] == "missing_authorization"

  def test_uses_an_explicit_operation_name_when_one_is_given(self, events: list[Captured]) -> None:
    verify_cron_secret("Bearer nope", PATH, operation="cron.invoice-reminders")
    assert events[0].context["operation"] == "cron.invoice-reminders"

  def test_reports_nothing_on_a_successful_auth_and_clears_the_streak(self, events: list[Captured]) -> None:
    verify_cron_secret("Bearer wrong", PATH)
    assert len(events) == 1
    assert verify_cron_secret("Bearer correct-secret", PATH) is None
    assert len(events) == 1
    verify_cron_secret("Bearer wrong", PATH)
    assert len(events) == 2
    assert events[1].context["consecutiveFailures"] == 1

  def test_can_be_told_not_to_report(self, events: list[Captured]) -> None:
    verify_cron_secret("Bearer wrong", PATH, report=False)
    assert events == []
