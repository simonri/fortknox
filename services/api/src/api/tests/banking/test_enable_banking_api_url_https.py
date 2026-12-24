"""Port of src/extensions/general/enable-banking/lib/__tests__/api-url-https.test.ts (3 cases): the direct Enable Banking
path sends the signed JWT, so the configured base URL must be https (api.open_banking.api_client.authenticated_fetch).
The base URL is read from settings per request, so no fresh import per case; NODE_ENV is settings.ENV."""

import pytest
from api.common import fetch as fetch_module
from api.mcp import service as connect
from api.open_banking.api_client import get_account_balances
from api.settings import Environment, settings
from httpx import Response

pytestmark = pytest.mark.asyncio


class Direct:
  def __init__(self) -> None:
    self.urls: list[str] = []
    self.minted = 0


@pytest.fixture
def direct(monkeypatch: pytest.MonkeyPatch) -> Direct:
  state = Direct()

  async def fetch(url: str, _init: object = None) -> Response:
    state.urls.append(url)
    return Response(200, json={"balances": []})

  def header() -> str:
    state.minted += 1
    return "Bearer test-jwt"

  monkeypatch.setattr(fetch_module, "fetch", fetch)
  # No connector key: the direct path, where the JWT is sent.
  monkeypatch.setattr(connect, "bank_connector_mode", lambda company_id=None: None)
  monkeypatch.setattr(connect, "has_signing_credentials", lambda: True)
  monkeypatch.setattr(connect, "get_authorization_header", header)
  monkeypatch.setattr(settings, "ENABLE_BANKING_API_URL_PRODUCTION", "")
  return state


class TestDirectPathBaseUrlMustBeHttps:
  async def test_refuses_an_http_base_url_before_the_jwt_is_minted_or_sent(self, direct: Direct, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENABLE_BANKING_API_URL", "http://api.enablebanking.com")
    with pytest.raises(ValueError, match="ENABLE_BANKING_API_URL must be https"):
      await get_account_balances("acc-1")
    assert direct.urls == []
    assert direct.minted == 0

  async def test_sends_to_an_https_base_url(self, direct: Direct, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENABLE_BANKING_API_URL", "https://api.enablebanking.com")
    await get_account_balances("acc-1")
    assert direct.urls == ["https://api.enablebanking.com/accounts/acc-1/balances"]

  async def test_accepts_a_localhost_mock_in_test_refuses_it_in_production(self, direct: Direct, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ENABLE_BANKING_API_URL", "http://localhost:4010")
    await get_account_balances("acc-1")
    assert direct.urls == ["http://localhost:4010/accounts/acc-1/balances"]

    monkeypatch.setattr(settings, "ENV", Environment.production)
    direct.urls.clear()
    with pytest.raises(ValueError, match="must be https"):
      await get_account_balances("acc-1")
    assert direct.urls == []
