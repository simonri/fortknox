"""Port of src/lib/arkiv/__tests__/events.test.ts."""

from unittest.mock import Mock

import pytest
from api.arkiv import events
from api.arkiv.events import capture_arkiv_event


@pytest.fixture
def capture(monkeypatch: pytest.MonkeyPatch) -> Mock:
  client = Mock()
  monkeypatch.setattr(events, "get_posthog_server", lambda: client)
  return client.capture


def test_sends_the_event_as_the_person_when_one_acted_grouped_on_the_company(capture: Mock) -> None:
  capture_arkiv_event("arkiv_missing_resolved", {"companyId": "co-1", "userId": "user-1", "rule": "loan", "note": "not_exists"})
  capture.assert_called_once_with(
    "arkiv_missing_resolved", distinct_id="user-1", properties={"rule": "loan", "note": "not_exists", "company_id": "co-1"}, groups={"company": "co-1"}
  )


def test_falls_back_to_the_company_as_the_actor_and_never_raises(capture: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
  capture_arkiv_event("arkiv_document_landed", {"companyId": "co-1", "doc_type": "agreement.loan"})
  assert capture.call_args.kwargs["distinct_id"] == "company:co-1"
  capture.side_effect = RuntimeError("down")
  capture_arkiv_event("arkiv_document_asked", {"companyId": "co-1"})
  assert capture.call_count == 2
  monkeypatch.setattr(events, "get_posthog_server", lambda: None)
  capture_arkiv_event("arkiv_document_asked", {"companyId": "co-1"})
  assert capture.call_count == 2
