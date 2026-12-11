"""Port of src/__tests__/instrumentation.test.ts: onRequestError (api.common.analytics.request_errors) sends the path
and the error redacted."""

import json

import pytest
from api.common.analytics import request_errors
from api.tests.platform.test_analytics_server import FakePostHog


def scope_for(path: str, query: str = "") -> dict[str, object]:
  return {"type": "http", "path": path, "query_string": query.encode(), "method": "GET", "headers": [(b"x-posthog-distinct-id", b"d1")]}


class TestOnRequestError:
  @pytest.mark.asyncio
  async def test_sends_the_path_without_the_org_number_in_its_query_string(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakePostHog()
    flushed: list[bool] = []

    async def flush() -> None:
      flushed.append(True)

    monkeypatch.setattr(request_errors, "get_posthog_server", lambda: fake)
    monkeypatch.setattr(request_errors, "aflush_analytics", flush)
    await request_errors.capture_request_error(RuntimeError("lookup failed"), scope_for("/company/check-org-number", "org_number=8001011234"))

    assert len(fake.exceptions) == 1
    error, kwargs = fake.exceptions[0]
    assert kwargs["distinct_id"] == "d1"
    assert kwargs["properties"] == {"path": "/company/check-org-number?org_number=[REDACTED]", "method": "GET"}
    assert "8001011234" not in json.dumps(kwargs["properties"])
    assert str(error) == "lookup failed"
    assert flushed == [True]

  @pytest.mark.asyncio
  async def test_redacts_a_personnummer_quoted_in_the_error_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakePostHog()
    monkeypatch.setattr(request_errors, "get_posthog_server", lambda: fake)
    await request_errors.capture_request_error(RuntimeError("no company 800101-1234"), scope_for("/x"))

    error, kwargs = fake.exceptions[0]
    assert isinstance(error, Exception)
    assert str(error) == "[REDACTED]"
    assert kwargs["properties"]["path"] == "/x"
