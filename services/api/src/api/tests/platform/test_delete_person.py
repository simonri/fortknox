"""Port of src/lib/analytics/__tests__/delete-person.test.ts (3)."""

import json
from typing import Any

import httpx
import pytest
from api.common.analytics.delete_person import delete_posthog_person
from api.common.fetch import FetchInit
from api.settings import settings

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "SELF_HOSTED", "false")
  monkeypatch.setattr(settings, "POSTHOG_PROJECT_TOKEN", "phc_test")
  monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", "phx_secret")
  monkeypatch.setattr(settings, "POSTHOG_PROJECT_ID", "12345")
  monkeypatch.setattr(settings, "POSTHOG_APP_HOST", "")


class FakeFetch:
  def __init__(self, status: int = 202, error: Exception | None = None) -> None:
    self.status = status
    self.error = error
    self.calls: list[tuple[str, FetchInit]] = []

  async def __call__(self, url: str, init: FetchInit) -> httpx.Response:
    self.calls.append((url, init))
    if self.error is not None:
      raise self.error
    return httpx.Response(self.status)


class TestDeletePostHogPerson:
  async def test_asks_posthog_to_delete_the_person_with_their_events_and_recordings(self) -> None:
    fetch = FakeFetch(202)
    assert await delete_posthog_person("user-1", fetch) == "deleted"
    url, init = fetch.calls[0]
    assert url == "https://eu.posthog.com/api/projects/12345/persons/bulk_delete/"
    assert init.get("method") == "POST"
    headers: Any = init.get("headers")
    assert headers["Authorization"] == "Bearer phx_secret"
    assert json.loads(init.get("body") or "") == {"distinct_ids": ["user-1"], "delete_events": True, "delete_recordings": True}

  async def test_skips_without_a_key_or_project_id_and_on_a_self_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = FakeFetch()
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", "")
    assert await delete_posthog_person("user-1", fetch) == "skipped"
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", "phx_secret")
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    assert await delete_posthog_person("user-1", fetch) == "skipped"
    assert fetch.calls == []

  async def test_never_raises_a_refusal_or_a_network_error_is_reported_as_failed(self) -> None:
    assert await delete_posthog_person("user-1", FakeFetch(403)) == "failed"
    assert await delete_posthog_person("user-1", FakeFetch(error=OSError("offline"))) == "failed"
