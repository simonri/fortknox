"""Accounted's src/lib/auth/__tests__/oauth-flow-binding.test.ts against api.auth.oauth_flow_binding.

The TS mocked createClient().auth.getUser (the cookie session); here the session reader the caller passes plays
that part (the bearer-authenticated user, DECISIONS 2026-11-16). The trusted-origin resolution is tenancy's double
with books.partner.example as the one registered brand host, as the TS mocked resolveBrandResultByHost;
NEXT_PUBLIC_APP_URL is FORTKNOX_FRONTEND_BASE_URL.
"""

import json
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from api.auth.oauth_flow_binding import FLOW_INITIATOR_MISMATCH_MESSAGE, build_login_redirect, redact_user_id, require_flow_initiator
from api.settings import settings
from api.tests.auth.fake_requests import make_request
from api.tests.auth.tenancy_doubles import Tenancy, make_brand

pytestmark = pytest.mark.asyncio

CALLBACK_URL = "https://app.example.se/api/extensions/stripe/callback?code=ac_123&state=state-1"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, tenancy: Tenancy) -> Tenancy:
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.example.se")
  tenancy.canonical = "https://app.example.se"
  tenancy.brands["books.partner.example"] = make_brand(domain="books.partner.example")
  return tenancy


def session_with(user_id: str | None, error: BaseException | None = None):
  calls: list[None] = []

  async def read() -> str | None:
    calls.append(None)
    if error is not None:
      raise error
    return user_id

  read.calls = calls  # type: ignore[attr-defined]
  return read


def location(response) -> str:
  return response.headers["location"]


def origin_of(url: str) -> str:
  parts = urlsplit(url)
  return f"{parts.scheme}://{parts.netloc}"


class TestRequireFlowInitiator:
  async def test_passes_when_the_session_belongs_to_the_initiator(self) -> None:
    read = session_with("user-1")
    result = await require_flow_initiator(make_request(CALLBACK_URL), "user-1", read_session_user_id=read)
    assert (result.ok, result.user_id) == (True, "user-1")
    assert len(read.calls) == 1  # type: ignore[attr-defined]

  async def test_refuses_with_a_403_envelope_when_a_different_user_completes_the_flow(self) -> None:
    result = await require_flow_initiator(make_request(CALLBACK_URL), "user-1", read_session_user_id=session_with("user-2"), flow="stripe.callback")
    assert result.ok is False
    assert result.reason == "mismatch"
    assert result.session_user_id == "user-2"
    assert result.response is not None and result.response.status_code == 403
    body = json.loads(bytes(result.response.body))
    assert body["error"]["code"] == "OAUTH_FLOW_INITIATOR_MISMATCH"
    assert body["error"]["message"] == FLOW_INITIATOR_MISMATCH_MESSAGE
    assert isinstance(body["error"]["message_en"], str)

  async def test_sends_an_anonymous_browser_to_login_with_the_callback_url_as_next(self) -> None:
    result = await require_flow_initiator(make_request(CALLBACK_URL), "user-1", read_session_user_id=session_with(None))
    assert (result.ok, result.reason) == (False, "no_session")
    assert result.response is not None and result.response.status_code == 307
    loc = urlsplit(location(result.response))
    assert origin_of(location(result.response)) == "https://app.example.se"
    assert loc.path == "/login"
    assert parse_qs(loc.query)["next"] == ["/api/extensions/stripe/callback?code=ac_123&state=state-1"]

  async def test_sends_an_anonymous_browser_to_the_recorded_brand_origin_when_the_caller_passes_one(self) -> None:
    result = await require_flow_initiator(
      make_request(CALLBACK_URL), "user-1", read_session_user_id=session_with(None), return_origin="https://books.partner.example"
    )
    assert (result.ok, result.reason) == (False, "no_session")
    assert result.response is not None
    loc = urlsplit(location(result.response))
    assert origin_of(location(result.response)) == "https://books.partner.example"
    assert loc.path == "/login"
    assert parse_qs(loc.query)["next"] == ["/api/extensions/stripe/callback?code=ac_123&state=state-1"]

  async def test_treats_a_get_user_error_as_no_session(self) -> None:
    result = await require_flow_initiator(make_request(CALLBACK_URL), "user-1", read_session_user_id=session_with(None, PermissionError("invalid JWT")))
    assert (result.ok, result.reason) == (False, "no_session")

  async def test_treats_a_thrown_client_error_as_no_session_instead_of_finalizing_on_a_guess(self) -> None:
    result = await require_flow_initiator(
      make_request(CALLBACK_URL), "user-1", read_session_user_id=session_with("user-1", RuntimeError("outside request scope"))
    )
    assert (result.ok, result.reason) == (False, "no_session")
    assert result.response is not None
    assert "/login?next=" in location(result.response)

  async def test_never_passes_on_an_empty_expected_id_even_when_someone_is_signed_in(self) -> None:
    result = await require_flow_initiator(make_request(CALLBACK_URL), "", read_session_user_id=session_with("user-2"))
    assert result.ok is False


class TestBuildLoginRedirect:
  async def test_falls_back_to_the_request_origin_when_the_app_url_is_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "")
    response = await build_login_redirect(make_request("http://localhost:3000/api/extensions/woocommerce/return?success=1&user_id=abc"))
    assert location(response) == "http://localhost:3000/login?next=" + quote("/api/extensions/woocommerce/return?success=1&user_id=abc", safe="")

  async def test_uses_a_recorded_origin_only_when_it_is_the_canonical_host_or_a_registered_white_label_host(self) -> None:
    request = make_request("https://app.example.se/api/extensions/stripe/callback?code=1&state=2")
    assert origin_of(location(await build_login_redirect(request, "https://books.partner.example"))) == "https://books.partner.example"
    assert origin_of(location(await build_login_redirect(request, "https://evil.example"))) == "https://app.example.se"
    assert origin_of(location(await build_login_redirect(request, "https://app.example.se"))) == "https://app.example.se"

  async def test_keeps_a_callback_that_arrived_on_a_registered_brand_host_on_that_host(self) -> None:
    on_brand = await build_login_redirect(make_request("https://books.partner.example/api/extensions/stripe/callback?code=1&state=2"))
    assert origin_of(location(on_brand)) == "https://books.partner.example"
    on_unknown = await build_login_redirect(make_request("https://evil.example/api/extensions/stripe/callback?code=1&state=2"))
    assert origin_of(location(on_unknown)) == "https://app.example.se"


class TestRedactUserId:
  async def test_keeps_only_a_correlation_prefix_of_a_uuid(self) -> None:
    assert redact_user_id("123e4567-e89b-12d3-a456-426614174000") == "123e4567..."

  async def test_handles_short_and_missing_ids(self) -> None:
    assert redact_user_id("user-1") == "user-1"
    assert redact_user_id(None) == "(none)"
