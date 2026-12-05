"""Accounted's src/lib/supabase/__tests__/request-repeat-report.test.ts against api.auth.request_repeat_report (same
scenarios, same expected values)."""

import json
from collections.abc import Iterator

import pytest
from api.auth.request_repeat_report import REPEAT_REPORT_THRESHOLD, describe_repeated_request, reaches_repeat_threshold, reset_repeat_report_for_tests


@pytest.fixture(autouse=True)
def fresh_counts() -> Iterator[None]:
  reset_repeat_report_for_tests()
  yield
  reset_repeat_report_for_tests()


class TestARequestOneSessionKeepsRepeating:
  def test_is_reported_once_on_the_request_that_reaches_the_threshold_within_a_minute(self) -> None:
    start = 1_000_000
    reports = [i for i in range(1, REPEAT_REPORT_THRESHOLD * 2 + 1) if reaches_repeat_threshold("user-1 GET /import", start + i * 100)]
    assert reports == [REPEAT_REPORT_THRESHOLD]

  def test_is_not_reported_at_a_poller_pace_and_counts_each_session_and_route_apart(self) -> None:
    start = 1_000_000
    reported = False
    # One request every 2 s for an hour.
    for i in range(1800):
      reported = reported or reaches_repeat_threshold("user-1 GET /api/import/sie/[id]", start + i * 2000)
    # Two sessions each just under the threshold in the same minute (JS ||= stops counting once one reported).
    for i in range(1, REPEAT_REPORT_THRESHOLD):
      reported = reported or reaches_repeat_threshold("user-2 GET /import", start + i)
      reported = reported or reaches_repeat_threshold("user-3 GET /import", start + i)
    assert reported is False

  def test_is_reported_again_in_a_later_minute_if_it_is_still_going(self) -> None:
    start = 1_000_000
    reports = sum(1 for i in range(1200) if reaches_repeat_threshold("user-1 GET /import", start + i * 111))
    # 133 s at 9 a second: the threshold is reached in each of the two full minutes.
    assert reports == 2

  def test_is_described_by_what_the_browser_says_about_it_with_parameter_names_and_no_values(self) -> None:
    description = describe_repeated_request(
      method="GET",
      url="https://app.example.se/import?mode=sie&job=4d1a0f21&mode=bank",
      headers={
        "sec-fetch-dest": "document",
        "sec-fetch-mode": "navigate",
        "sec-fetch-site": "same-origin",
        "referer": "https://app.example.se/settings/banking?select_accounts=secret",
        "user-agent": "Mozilla/5.0",
      },
    )
    assert {k: description[k] for k in ("method", "fetchDest", "fetchMode", "fetchSite", "refererPath", "queryKeys", "userAgent")} == {
      "method": "GET",
      "fetchDest": "document",
      "fetchMode": "navigate",
      "fetchSite": "same-origin",
      "refererPath": "/settings/banking",
      "queryKeys": ["job", "mode"],
      "userAgent": "Mozilla/5.0",
    }
    assert "4d1a0f21" not in json.dumps(description)
    assert "secret" not in json.dumps(description)

  def test_names_a_referring_page_by_its_route_never_by_a_token_in_its_path(self) -> None:
    description = describe_repeated_request(
      method="GET",
      url="https://app.example.se/api/invite/accept",
      headers={"referer": "https://app.example.se/invite/3f9c1a7e5b2d4c6f8a0b1c2d3e4f5a6b"},
    )
    assert description["refererPath"] == "/invite/*"

  def test_names_only_the_origin_of_a_page_on_another_site(self) -> None:
    description = describe_repeated_request(
      method="GET",
      url="https://app.example.se/import",
      headers={"referer": "https://other.example.com/some/path?q=1"},
    )
    assert description["refererPath"] == "https://other.example.com"
