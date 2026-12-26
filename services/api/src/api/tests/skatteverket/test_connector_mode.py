"""Port of src/extensions/general/skatteverket/__tests__/connector-mode.test.ts: the instance's side of the connector broker."""

import json
from typing import Any

import pytest
from api.mcp.service import skatteverket_connector_mode
from api.settings import settings
from api.skatteverket.connector_mode import (
  base_url_to_service,
  exchange_connector_code,
  parse_connector_code,
  refresh_connector_token,
  start_connector_authorization,
)
from api.tests.skatteverket.transport import Line

CONNECTOR = {"baseUrl": "https://app.hosted.example/api/connect/skv", "key": "gnubok_ck_test"}
CALLBACK = "https://app.hosted.example/api/extensions/ext/skatteverket/callback"
RETURN_URL = "https://instans.example.se/api/extensions/ext/skatteverket/callback"
START: dict[str, Any] = {"company_ref": "company-1", "return_url": RETURN_URL, "state": "inst-state", "code_challenge": "challenge-1234567890"}
HOSTS = ("https://api.test.skatteverket.se", "https://api.skatteverket.se")


@pytest.fixture(autouse=True)
def no_skatteverket_settings(monkeypatch: pytest.MonkeyPatch) -> None:
  for name in (
    "SKATTEVERKET_API_BASE_URL",
    "SKATTEVERKET_SKATTEKONTO_API_BASE_URL",
    "SKATTEVERKET_AGD_INLAMNING_API_BASE_URL",
    "SKATTEVERKET_AGD_PERIOD_API_BASE_URL",
    "SKATTEVERKET_OAUTH2_CLIENT_ID",
    "SKATTEVERKET_APIGW_CLIENT_ID",
    "CONNECTOR_KEY",
    "CONNECT_URL",
    "CONNECT_SKV_CANARY_COMPANIES",
  ):
    monkeypatch.setattr(settings, name, "")


class TestBaseUrlToService:
  @pytest.mark.parametrize("host", HOSTS)
  @pytest.mark.parametrize(
    ("path", "service"),
    [
      ("/momsdeklaration/v1", "moms"),
      ("/beskattning/skattekonto/v2", "skattekonto"),
      ("/arbetsgivardeklaration/inlamning/v1", "agd-inlamning"),
      ("/arbetsgivardeklaration/hanteraredovisningsperiod/v1", "agd-period"),
    ],
  )
  def test_maps_the_test_and_production_defaults(self, host: str, path: str, service: str) -> None:
    assert base_url_to_service(f"{host}{path}") == service

  def test_maps_a_configured_base_url_to_its_service(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SKATTEVERKET_AGD_PERIOD_API_BASE_URL", "https://mock.example/agd-hantera")
    assert base_url_to_service("https://mock.example/agd-hantera") == "agd-period"

  def test_ignores_a_trailing_slash(self) -> None:
    assert base_url_to_service("https://api.test.skatteverket.se/momsdeklaration/v1/") == "moms"

  def test_raises_on_an_unmapped_base(self) -> None:
    with pytest.raises(Exception, match="Okänd Skatteverket-tjänst"):
      base_url_to_service("https://api.test.skatteverket.se/nagot-annat/v1")


class TestParseConnectorCode:
  def test_reads_a_connector_code_from_a_broker_error_body(self) -> None:
    assert parse_connector_code('{"error":"x","code":"CONNECTOR_KEY_INVALID"}') == "CONNECTOR_KEY_INVALID"

  @pytest.mark.parametrize("body", ['{"error":"invalid_scope","code":"MISSING_SCOPE"}', "The required scopes are not authorized", "", "null", "[]"])
  def test_ignores_other_codes_and_bodies_that_are_not_json(self, body: str) -> None:
    assert parse_connector_code(body) is None


def test_connector_mode_needs_a_key_and_no_own_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
  assert skatteverket_connector_mode() is None
  monkeypatch.setattr(settings, "CONNECTOR_KEY", "gnubok_ck_test")
  monkeypatch.setattr(settings, "CONNECT_URL", "https://app.hosted.example")
  assert skatteverket_connector_mode() == CONNECTOR


def sent(line: Line) -> tuple[str, dict[str, Any], Any]:
  """The one request made: url, init and parsed body."""
  [(url, init)] = line.sent
  return url, init, json.loads(init["body"])


@pytest.mark.asyncio
class TestStartConnectorAuthorization:
  async def test_posts_the_broker_contract_and_unwraps_data(self, line: Line) -> None:
    authorize_url = "https://peroauth2.test.skatteverket.se/oauth2/v1/per/authorize?x=1"
    line.answers(200, {"data": {"authorize_url": authorize_url, "redirect_uri": CALLBACK, "connector_state": "signed-cs"}})
    started = await start_connector_authorization(CONNECTOR, **START)
    assert started == {"authorizeUrl": authorize_url, "redirectUri": CALLBACK, "connectorState": "signed-cs"}
    url, init, body = sent(line)
    assert url == "https://app.hosted.example/api/connect/skv/oauth/authorize-url"
    assert (init["method"], init["redirect"]) == ("POST", "error")
    assert init["headers"]["Authorization"] == "Bearer gnubok_ck_test"
    assert body == START

  async def test_raises_with_status_and_body_on_a_broker_refusal(self, line: Line) -> None:
    line.answers(403, {"error": "quota", "code": "CONNECTOR_QUOTA_EXCEEDED"})
    with pytest.raises(RuntimeError, match=r"403[\s\S]*CONNECTOR_QUOTA_EXCEEDED"):
      await start_connector_authorization(CONNECTOR, **START)

  @pytest.mark.parametrize("data", [{"authorize_url": "https://x.example"}, {"authorize_url": "https://x.example", "redirect_uri": CALLBACK}])
  async def test_raises_on_a_malformed_broker_response(self, line: Line, data: dict[str, str]) -> None:
    line.answers(200, {"data": data})
    with pytest.raises(RuntimeError, match="oväntat svar"):
      await start_connector_authorization(CONNECTOR, **START)


@pytest.mark.asyncio
class TestConnectorTokens:
  async def test_exchanges_the_code_with_the_connector_state_and_no_client_credentials(self, line: Line) -> None:
    line.answers(200, {"data": {"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": "momsdeklaration"}})
    data = await exchange_connector_code(CONNECTOR, code="auth-code", redirect_uri=CALLBACK, code_verifier="verifier-1", connector_state="signed-cs")
    assert data["access_token"] == "at"
    url, init, body = sent(line)
    assert url == "https://app.hosted.example/api/connect/skv/oauth/token"
    # A followed redirect would resend the connector key and the code elsewhere.
    assert init["redirect"] == "error"
    assert body == {
      "grant_type": "authorization_code",
      "code": "auth-code",
      "redirect_uri": CALLBACK,
      "code_verifier": "verifier-1",
      "connector_state": "signed-cs",
    }
    assert "client_id" not in init["body"]
    assert "client_secret" not in init["body"]

  async def test_refreshes_and_unwraps_data(self, line: Line) -> None:
    tokens = {"access_token": "at2", "refresh_token": "rt2", "expires_in": 3600, "scope": "s"}
    line.answers(200, {"data": tokens})
    assert await refresh_connector_token(CONNECTOR, "rt1") == tokens
    assert sent(line)[2] == {"grant_type": "refresh_token", "refresh_token": "rt1"}

  async def test_a_connection_the_broker_does_not_own_is_in_the_message(self, line: Line) -> None:
    # The dead-refresh-token classifier of api_client matches this shape.
    line.answers(404, {"error": "Unknown connection for this key", "code": "CONNECTOR_NOT_OWNED"})
    with pytest.raises(RuntimeError, match=r"refresh failed \(404\)[\s\S]*CONNECTOR_NOT_OWNED"):
      await refresh_connector_token(CONNECTOR, "rt-dead")
