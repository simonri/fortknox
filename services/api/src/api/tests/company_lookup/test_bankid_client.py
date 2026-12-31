"""TIC's Identity API client (port of src/extensions/general/tic/__tests__/bankid-client.test.ts, and the failures it left out)."""

import json
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.abort import timeout_error
from api.company_lookup.tic import bankid_client as client
from api.company_lookup.tic.tic_types import TICAPIError
from api.settings import settings

BASE_URL = "https://id.example.test/api/v1"
API_KEY = "test-identity-key"
USER = {"personalNumber": "199001011234", "givenName": "Test", "surname": "Testsson", "name": "Test Testsson"}


class Tic:
  """`fetch` as TIC: answers with the status and body set, or raises what is set."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.answer: httpx.Response | Exception = httpx.Response(200, json={})

  def answers(self, status: int, body: Any = None) -> None:
    self.answer = httpx.Response(status) if body is None else httpx.Response(status, content=body if isinstance(body, str) else json.dumps(body))

  async def fetch(self, url: str, init: Any = None) -> httpx.Response:
    self.calls.append((url, dict(init or {})))
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer

  @property
  def last(self) -> tuple[str, dict[str, Any]]:
    return self.calls[-1]


@pytest.fixture
def tic(monkeypatch: pytest.MonkeyPatch) -> Tic:
  tic = Tic()
  monkeypatch.setattr(fetch_module, "fetch", tic.fetch)
  monkeypatch.setattr(settings, "TIC_IDENTITY_API_KEY", API_KEY)
  monkeypatch.setattr(settings, "TIC_IDENTITY_API_URL", BASE_URL)
  return tic


@pytest.mark.asyncio
class TestStartBankIdAuth:
  async def test_posts_the_ip_and_the_user_agent(self, tic: Tic) -> None:
    tic.answers(200, {"sessionId": "test-session", "autoStartToken": "auto-token", "qrStartToken": "qr-token", "qrStartSecret": "qr-secret"})
    result = await client.start_bankid_auth("192.168.1.1", "TestAgent")
    url, init = tic.last
    assert (init["method"], url) == ("POST", f"{BASE_URL}/auth/bankid/start")
    assert init["headers"] == {"X-Api-Key": API_KEY, "Accept": "application/json", "Content-Type": "application/json"}
    assert json.loads(init["body"]) == {"endUserIp": "192.168.1.1", "userAgent": "TestAgent"}
    assert result["sessionId"] == "test-session"

  async def test_throws_not_configured_when_the_api_key_is_missing(self, tic: Tic, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TIC_IDENTITY_API_KEY", "")
    with pytest.raises(TICAPIError) as refused:
      await client.start_bankid_auth("1.1.1.1")
    assert refused.value.code == "NOT_CONFIGURED"
    assert tic.calls == []

  async def test_throws_rate_limit_exceeded_on_429(self, tic: Tic) -> None:
    tic.answers(429, "Too many requests")
    with pytest.raises(TICAPIError) as refused:
      await client.start_bankid_auth("1.1.1.1")
    assert (refused.value.status_code, refused.value.code) == (429, "RATE_LIMIT_EXCEEDED")

  async def test_uses_the_production_url_when_none_is_set(self, tic: Tic, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TIC_IDENTITY_API_URL", "")
    await client.start_bankid_auth("1.1.1.1")
    assert tic.last[0] == "https://id.tic.io/api/v1/auth/bankid/start"


@pytest.mark.asyncio
class TestPollBankIdSession:
  async def test_posts_to_the_sessions_poll(self, tic: Tic) -> None:
    tic.answers(200, {"sessionId": "test-session", "status": "pending", "hintCode": "outstandingTransaction", "message": "Starta BankID-appen"})
    result = await client.poll_bankid_session("test-session")
    url, init = tic.last
    assert (init["method"], url) == ("POST", f"{BASE_URL}/auth/test-session/poll")
    assert "body" not in init
    assert (result["status"], result["message"]) == ("pending", "Starta BankID-appen")

  async def test_returns_complete_status_with_user_data(self, tic: Tic) -> None:
    tic.answers(200, {"sessionId": "test-session", "status": "complete", "user": USER})
    result = await client.poll_bankid_session("test-session")
    assert result["status"] == "complete"
    assert result["user"]["personalNumber"] == "199001011234"

  async def test_returns_failed_status_on_410_gone(self, tic: Tic) -> None:
    tic.answers(410, {"sessionId": "test-session", "status": "failed", "hintCode": "userCancel", "error": "authentication_failed"})
    assert (await client.poll_bankid_session("test-session"))["status"] == "failed"


@pytest.mark.asyncio
class TestCollectBankIdResult:
  async def test_gets_the_sessions_collect(self, tic: Tic) -> None:
    tic.answers(200, {"sessionId": "test-session", "status": "complete", "user": USER})
    result = await client.collect_bankid_result("test-session")
    url, init = tic.last
    assert (init["method"], url) == ("GET", f"{BASE_URL}/auth/test-session/collect")
    assert result["user"]["name"] == "Test Testsson"


@pytest.mark.asyncio
class TestStartBankIdSign:
  async def test_posts_the_texts_and_the_personnummer_lock(self, tic: Tic) -> None:
    tic.answers(200, {"sessionId": "sign-session", "autoStartToken": "a", "qrStartToken": "q", "qrStartSecret": "s"})
    result = await client.start_bankid_sign(
      {
        "endUserIp": "192.168.1.1",
        "userVisibleData": "Jag signerar *Avtal*",
        "userVisibleDataFormat": "simpleMarkdownV1",
        "userNonVisibleData": '{"sha256":"abc"}',
        "personalNumber": "199001011234",
      }
    )
    url, init = tic.last
    assert (init["method"], url) == ("POST", f"{BASE_URL}/auth/bankid/sign")
    assert json.loads(init["body"]) == {
      "endUserIp": "192.168.1.1",
      "userVisibleData": "Jag signerar *Avtal*",
      "userVisibleDataFormat": "simpleMarkdownV1",
      "userNonVisibleData": '{"sha256":"abc"}',
      "personalNumber": "199001011234",
    }
    assert result["sessionId"] == "sign-session"


@pytest.mark.asyncio
class TestCancelBankIdSession:
  async def test_deletes_the_session(self, tic: Tic) -> None:
    tic.answers(204)
    await client.cancel_bankid_session("test-session")
    url, init = tic.last
    assert (init["method"], url) == ("DELETE", f"{BASE_URL}/auth/test-session")


@pytest.mark.asyncio
class TestFailures:
  async def test_an_error_answer_carries_its_status_and_text(self, tic: Tic) -> None:
    tic.answers(400, "invalidParameters:No such order")
    with pytest.raises(TICAPIError, match="TIC Identity API error: invalidParameters:No such order") as refused:
      await client.poll_bankid_session("s")
    assert refused.value.status_code == 400

  async def test_a_timeout_has_its_own_code(self, tic: Tic) -> None:
    tic.answer = timeout_error()
    with pytest.raises(TICAPIError, match="Request timeout") as refused:
      await client.poll_bankid_session("s")
    assert refused.value.code == "TIMEOUT"

  async def test_a_network_failure_has_neither_status_nor_code(self, tic: Tic) -> None:
    tic.answer = httpx.ConnectError("no route")
    with pytest.raises(TICAPIError, match="TIC Identity API request failed: no route") as refused:
      await client.poll_bankid_session("s")
    assert (refused.value.status_code, refused.value.code) == (None, None)


@pytest.mark.asyncio
class TestEnrichment:
  async def test_requests_the_types_for_the_session(self, tic: Tic) -> None:
    await client.request_enrichment("s", ["SPAR", "CompanyRoles"])
    url, init = tic.last
    assert (init["method"], url) == ("POST", f"{BASE_URL}/enrichment")
    assert json.loads(init["body"]) == {"sessionId": "s", "types": ["SPAR", "CompanyRoles"]}

  @pytest.mark.parametrize("secure_url", ["/api/v1/enrichment/data/abc", "https://id.example.test/api/v1/enrichment/data/abc"])
  async def test_fetches_the_one_time_url_without_the_api_key(self, tic: Tic, secure_url: str) -> None:
    await client.fetch_enrichment_data(secure_url)
    url, init = tic.last
    assert url == "https://id.example.test/api/v1/enrichment/data/abc"
    assert init["headers"] == {"Accept": "application/json"}

  async def test_an_already_fetched_url_is_token_expired(self, tic: Tic) -> None:
    tic.answers(410, "gone")
    with pytest.raises(TICAPIError) as refused:
      await client.fetch_enrichment_data("/api/v1/enrichment/data/abc")
    assert (refused.value.status_code, refused.value.code) == (410, "TOKEN_EXPIRED")
