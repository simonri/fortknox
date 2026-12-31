"""Port of src/extensions/general/whatsapp-inbox/__tests__/webhook-verify.test.ts."""

import hashlib
import hmac

import httpx
import pytest
from api.settings import settings
from api.tests.channels.whatsapp_harness import WEBHOOK
from api.whatsapp.webhook_verify import verify_challenge_token, verify_meta_signature

SECRET = "meta-app-secret"


def sign(body: bytes, secret: str = SECRET) -> str:
  return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class TestVerifyMetaSignature:
  def test_accepts_a_valid_signature(self) -> None:
    body = b'{"object":"whatsapp_business_account"}'
    assert verify_meta_signature(body, sign(body), SECRET) is True

  def test_rejects_a_signature_made_with_the_wrong_secret(self) -> None:
    body = b'{"a":1}'
    assert verify_meta_signature(body, sign(body, "forged-secret"), SECRET) is False

  def test_rejects_a_signature_over_a_different_body(self) -> None:
    assert verify_meta_signature(b'{"a":2}', sign(b'{"a":1}'), SECRET) is False

  @pytest.mark.parametrize("header", ["sha256=zzzz-not-hex", "sha256=", "garbage"])
  def test_rejects_a_malformed_header_without_raising(self, header: str) -> None:
    assert verify_meta_signature(b"{}", header, SECRET) is False

  def test_rejects_a_missing_header(self) -> None:
    assert verify_meta_signature(b"{}", None, SECRET) is False

  def test_rejects_when_the_secret_is_empty(self) -> None:
    assert verify_meta_signature(b"{}", sign(b"{}"), "") is False
    assert verify_meta_signature(b"{}", sign(b"{}", ""), "") is False


class TestVerifyChallengeToken:
  def test_accepts_an_exact_match(self) -> None:
    assert verify_challenge_token("tok-123", "tok-123") is True

  @pytest.mark.parametrize("token", ["tok-124", "tok-1234"])
  def test_rejects_mismatches_and_length_differences(self, token: str) -> None:
    assert verify_challenge_token(token, "tok-123") is False

  def test_rejects_missing_values(self) -> None:
    assert verify_challenge_token(None, "tok-123") is False
    assert verify_challenge_token("tok-123", None) is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("whatsapp_registered")
class TestTheSubscriptionHandshake:
  asked = {"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "1158201444"}

  async def test_echoes_the_challenge_as_plain_text(self, client: httpx.AsyncClient, whatsapp_settings: pytest.MonkeyPatch) -> None:
    response = await client.get(WEBHOOK, params=self.asked)
    assert (response.status_code, response.text) == (200, "1158201444")
    assert "text/plain" in response.headers["content-type"]

  async def test_403s_on_a_wrong_verify_token(self, client: httpx.AsyncClient, whatsapp_settings: pytest.MonkeyPatch) -> None:
    assert (await client.get(WEBHOOK, params={**self.asked, "hub.verify_token": "wrong-token"})).status_code == 403

  async def test_403s_on_a_missing_mode(self, client: httpx.AsyncClient, whatsapp_settings: pytest.MonkeyPatch) -> None:
    asked = {key: value for key, value in self.asked.items() if key != "hub.mode"}
    assert (await client.get(WEBHOOK, params=asked)).status_code == 403

  async def test_503s_when_no_verify_token_is_configured(self, client: httpx.AsyncClient, whatsapp_settings: pytest.MonkeyPatch) -> None:
    whatsapp_settings.setattr(settings, "WHATSAPP_VERIFY_TOKEN", "")
    assert (await client.get(WEBHOOK, params=self.asked)).status_code == 503
