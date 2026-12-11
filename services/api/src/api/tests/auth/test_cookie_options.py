"""Port of src/lib/supabase/__tests__/cookie-options.test.ts (ported early by auth.delta.01).

The two supabaseAuthCookieOptions cases have no counterpart: the Auth0 session is not a cookie the API writes.
"""

import pytest
from api.auth.cookie_options import expired_cookie_options, http_only_cookie_options, request_protocol_from_headers, should_use_secure_cookies
from api.settings import Environment, settings
from starlette.datastructures import Headers


def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "ENV", Environment.production)
  monkeypatch.setattr(settings, "SELF_HOSTED", "")
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.accounted.se")


def self_hosted(monkeypatch: pytest.MonkeyPatch, app_url: str) -> None:
  monkeypatch.setattr(settings, "ENV", Environment.production)
  monkeypatch.setattr(settings, "SELF_HOSTED", "true")
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", app_url)


class TestShouldUseSecureCookies:
  def test_is_secure_on_the_hosted_product_in_production(self, monkeypatch: pytest.MonkeyPatch) -> None:
    hosted(monkeypatch)
    assert should_use_secure_cookies() is True
    # Even when the request protocol is reported as http: the hosted product is https-only.
    assert should_use_secure_cookies("http") is True

  def test_is_not_secure_on_a_plain_http_self_hosted_install(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self_hosted(monkeypatch, "http://192.168.1.20:3000")
    assert should_use_secure_cookies() is False
    assert should_use_secure_cookies("http:") is False

  def test_is_secure_on_a_self_hosted_install_served_over_https(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self_hosted(monkeypatch, "https://bok.example.se")
    assert should_use_secure_cookies() is True

  def test_is_secure_whenever_the_request_itself_arrived_over_https(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self_hosted(monkeypatch, "http://192.168.1.20:3000")
    assert should_use_secure_cookies("https") is True
    assert should_use_secure_cookies("https:") is True
    monkeypatch.setattr(settings, "ENV", Environment.development)
    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    assert should_use_secure_cookies("https:") is True

  def test_is_not_secure_in_local_http_development(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.development)
    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://localhost:3000")
    assert should_use_secure_cookies("http:") is False

  def test_treats_an_unreplaced_docker_sentinel_as_not_https(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self_hosted(monkeypatch, "__NEXT_PUBLIC_APP_URL__")
    assert should_use_secure_cookies() is False


class TestRequestProtocolFromHeaders:
  def test_reads_the_first_hop_of_x_forwarded_proto(self) -> None:
    assert request_protocol_from_headers(Headers({"x-forwarded-proto": "https, http"})) == "https"
    assert request_protocol_from_headers(Headers({"x-forwarded-proto": "HTTP"})) == "http"
    assert request_protocol_from_headers(Headers({})) is None
    assert request_protocol_from_headers(None) is None


class TestCookieOptionShapes:
  def test_builds_http_only_options_with_and_without_a_lifetime(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self_hosted(monkeypatch, "http://nas.local:3000")
    assert http_only_cookie_options(60) == {"path": "/", "same_site": "lax", "http_only": True, "secure": False, "max_age": 60}
    assert "max_age" not in http_only_cookie_options()

  def test_deletes_with_the_same_attributes_and_max_age_0(self, monkeypatch: pytest.MonkeyPatch) -> None:
    hosted(monkeypatch)
    assert expired_cookie_options() == {"path": "/", "same_site": "lax", "http_only": True, "secure": True, "max_age": 0}
