"""Ports of src/extensions/general/skatteverket/__tests__/oauth-connector.test.ts, oauth-direct.test.ts and oauth-scopes.test.ts:
the `per` flow direct at Skatteverket and through the connector broker, faked at the one `fetch`."""

import json
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from api.common import fetch as fetch_module
from api.mcp.skatteverket_oauth import skv_default_scopes
from api.settings import settings
from api.skatteverket.oauth import build_authorize_url, exchange_code_for_tokens, refresh_access_token

CALLBACK = "https://app.example/callback"
SKV_TOKEN_URL = "https://peroauth2.test.skatteverket.se/oauth2/v1/per/token"
BROKER_TOKEN_URL = "https://app.hosted.example/api/connect/skv/oauth/token"

EXPECTED_SCOPES = "momsdeklaration inkforetag skahmst skattekonto ska agd agdredovisningperiod"
"""Byte for byte: Skatteverket grants per scope token, and each was added after a live filing broke without it."""


class TokenEndpoint:
  def __init__(self) -> None:
    self.sent: list[tuple[str, dict[str, Any]]] = []
    self.reply: tuple[int, Any] = (200, {})

  async def fetch(self, url: str, init: dict[str, Any] | None = None) -> httpx.Response:
    self.sent.append((url, init or {}))
    status, body = self.reply
    return httpx.Response(status, json=body)

  def form(self) -> dict[str, str]:
    return {name: value[0] for name, value in parse_qs(self.sent[0][1]["body"]).items()}


@pytest.fixture(autouse=True)
def endpoint(monkeypatch: pytest.MonkeyPatch) -> TokenEndpoint:
  for name in (
    "SKATTEVERKET_OAUTH2_CLIENT_ID",
    "SKATTEVERKET_OAUTH2_CLIENT_SECRET",
    "SKATTEVERKET_APIGW_CLIENT_ID",
    "SKATTEVERKET_OAUTH_BASE_URL",
    "CONNECTOR_KEY",
    "CONNECT_URL",
    "CONNECT_SKV_CANARY_COMPANIES",
  ):
    monkeypatch.setattr(settings, name, "")
  endpoint = TokenEndpoint()
  monkeypatch.setattr(fetch_module, "fetch", endpoint.fetch)
  return endpoint


@pytest.fixture
def connector(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CONNECTOR_KEY", "gnubok_ck_test")
  monkeypatch.setattr(settings, "CONNECT_URL", "https://app.hosted.example")


@pytest.fixture
def own_client(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "SKATTEVERKET_OAUTH2_CLIENT_ID", "own-client")
  monkeypatch.setattr(settings, "SKATTEVERKET_OAUTH2_CLIENT_SECRET", "own-secret")


@pytest.mark.usefixtures("connector")
class TestThroughTheConnector:
  @pytest.mark.asyncio
  async def test_exchanges_at_the_broker_and_unwraps_its_envelope(self, endpoint: TokenEndpoint) -> None:
    endpoint.reply = (200, {"data": {"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": "momsdeklaration ska"}})
    before = int(time.time() * 1000)
    tokens = await exchange_code_for_tokens("auth-code", "https://app.hosted.example/api/extensions/ext/skatteverket/callback", "verifier-1", "signed-cs")
    assert (tokens.access_token, tokens.refresh_token, tokens.refresh_count, tokens.scope) == ("at", "rt", 0, "momsdeklaration ska")
    assert tokens.expires_at >= before + 3_600_000
    [(url, init)] = endpoint.sent
    assert url == BROKER_TOKEN_URL
    assert init["headers"]["Authorization"] == "Bearer gnubok_ck_test"
    body = json.loads(init["body"])
    assert (body["grant_type"], body["connector_state"], body["code_verifier"]) == ("authorization_code", "signed-cs", "verifier-1")
    # The instance has no client of its own to name.
    assert "client_id" not in init["body"]
    assert "client_secret" not in init["body"]

  @pytest.mark.asyncio
  async def test_refuses_an_exchange_without_a_connector_state(self, endpoint: TokenEndpoint) -> None:
    endpoint.reply = (200, {"data": {"access_token": "at"}})
    with pytest.raises(RuntimeError, match="connector_state saknas"):
      await exchange_code_for_tokens("auth-code", "https://x.example/cb", "verifier-1")
    assert endpoint.sent == []

  @pytest.mark.asyncio
  async def test_refreshes_at_the_broker_and_counts_the_refresh(self, endpoint: TokenEndpoint) -> None:
    endpoint.reply = (200, {"data": {"access_token": "at2", "refresh_token": "rt2", "expires_in": 3600, "scope": "s"}})
    tokens = await refresh_access_token("rt1", 3)
    assert (tokens.access_token, tokens.refresh_token, tokens.refresh_count) == ("at2", "rt2", 4)
    [(url, init)] = endpoint.sent
    assert url == BROKER_TOKEN_URL
    assert json.loads(init["body"]) == {"grant_type": "refresh_token", "refresh_token": "rt1"}


@pytest.mark.usefixtures("connector", "own_client")
class TestOwnCredentialsTurnTheConnectorOff:
  @pytest.mark.asyncio
  async def test_exchanges_at_skatteverket_with_the_client_in_the_form(self, endpoint: TokenEndpoint) -> None:
    endpoint.reply = (200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": "momsdeklaration"})
    # A connector_state that outlived a change of credentials is ignored.
    tokens = await exchange_code_for_tokens("auth-code", "https://x.example/cb", "v1", "stale-cs")
    assert tokens.access_token == "at"
    [(url, init)] = endpoint.sent
    assert url == SKV_TOKEN_URL
    form = endpoint.form()
    assert (form["client_id"], form["client_secret"]) == ("own-client", "own-secret")
    assert "connector_state" not in form
    assert "Authorization" not in init["headers"]

  @pytest.mark.asyncio
  async def test_refreshes_at_skatteverket(self, endpoint: TokenEndpoint) -> None:
    endpoint.reply = (200, {"access_token": "at2", "refresh_token": "rt2", "expires_in": 3600})
    assert (await refresh_access_token("rt1", 0)).refresh_count == 1
    assert endpoint.sent[0][0] == SKV_TOKEN_URL
    assert (endpoint.form()["grant_type"], endpoint.form()["client_id"]) == ("refresh_token", "own-client")


@pytest.mark.usefixtures("own_client")
class TestDirect:
  def test_asks_for_the_pinned_scopes(self) -> None:
    assert requested_scope() == EXPECTED_SCOPES
    assert skv_default_scopes() == EXPECTED_SCOPES

  @pytest.mark.asyncio
  async def test_exchanges_without_following_a_redirect(self, endpoint: TokenEndpoint) -> None:
    endpoint.reply = (200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600})
    tokens = await exchange_code_for_tokens("code-1", CALLBACK, "verifier-1")
    assert (tokens.access_token, tokens.refresh_count, tokens.scope) == ("at", 0, EXPECTED_SCOPES)
    [(url, init)] = endpoint.sent
    assert (url, init["redirect"]) == (SKV_TOKEN_URL, "error")
    assert (endpoint.form()["client_secret"], endpoint.form()["code_verifier"]) == ("own-secret", "verifier-1")

  @pytest.mark.asyncio
  async def test_refreshes_without_following_a_redirect(self, endpoint: TokenEndpoint) -> None:
    endpoint.reply = (200, {"access_token": "at2", "refresh_token": "rt2", "expires_in": 3600})
    tokens = await refresh_access_token("rt1", 2)
    assert (tokens.access_token, tokens.refresh_token, tokens.refresh_count) == ("at2", "rt2", 3)
    assert endpoint.sent[0][1]["redirect"] == "error"

  @pytest.mark.asyncio
  async def test_keeps_the_message_the_dead_refresh_classifier_reads(self, endpoint: TokenEndpoint) -> None:
    endpoint.reply = (404, {"error": "id_not_found"})
    with pytest.raises(RuntimeError, match=r"^Skatteverket token refresh failed \(404\): .*id_not_found"):
      await refresh_access_token("rt1", 0)

  @pytest.mark.asyncio
  async def test_refuses_a_plaintext_base_url_before_sending_a_credential(self, endpoint: TokenEndpoint, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SKATTEVERKET_OAUTH_BASE_URL", "http://oauth.example/per")
    with pytest.raises(Exception, match="https"):
      build_authorize_url(CALLBACK, "state-1")
    with pytest.raises(Exception, match="https"):
      await exchange_code_for_tokens("code-1", CALLBACK)
    with pytest.raises(Exception, match="https"):
      await refresh_access_token("rt1", 0)
    assert endpoint.sent == []


def requested_scope(**options: str) -> str:
  return parse_qs(urlsplit(build_authorize_url(CALLBACK, "state-1", **options)).query)["scope"][0]


@pytest.mark.usefixtures("own_client")
class TestScopes:
  """Skatteverket issues a token without a removed scope happily; the 403 comes from the one API that needed it."""

  def test_asks_for_both_agi_scopes(self) -> None:
    # `agd` submits and signs; `agdredovisningperiod` reads the kvittens.
    assert {"agd", "agdredovisningperiod"} <= set(requested_scope().split(" "))

  @pytest.mark.parametrize("scope", ["ska", "momsdeklaration"])
  def test_keeps_the_interactive_scopes(self, scope: str) -> None:
    assert scope in requested_scope().split(" ")

  def test_an_explicit_scope_replaces_the_defaults(self) -> None:
    assert requested_scope(scope="agd") == "agd"
