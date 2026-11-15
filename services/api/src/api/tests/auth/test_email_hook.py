"""Accounted's src/app/api/auth/email-hook/__tests__/route.test.ts against POST /auth/email-hook, over the real app.

The payload contract is GoTrue's Send Email hook, signed with Standard Webhooks exactly as the TS computed it. The
email service is a recorder (the TS mocked getEmailService); getBranding and tenancy's brand registry are doubles,
with app.siffra.se the one registered brand host. SUPABASE_SEND_EMAIL_HOOK_SECRET is FORTKNOX_AUTH_EMAIL_HOOK_SECRET.
The it.each over untrusted redirect_to values is one parametrized case.
"""

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import replace
from typing import Any

import httpx
import pytest
from api.companies import service as companies_service
from api.companies.service import BrandResult
from api.mailer.service import SendEmailResult
from api.settings import settings
from api.tests.auth.mail_doubles import Mailer
from api.tests.auth.tenancy_doubles import Tenancy, make_brand

pytestmark = pytest.mark.asyncio

KEY = os.urandom(24)
SECRET = f"v1,whsec_{base64.b64encode(KEY).decode()}"
CANONICAL = "https://app.gnubok.se"
BRAND_HOST = "app.siffra.se"
SIFFRA = make_brand(
  domain="app.siffra.se",
  app_name="Siffra",
  support_email="support@siffra.se",
  auth_email_from="noreply@post.siffra.se",
  sender_domain="post.siffra.se",
  sender_domain_status="verified",
  resend_domain_id="rd-1",
  signup_mode="open",
)


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch, tenancy: Tenancy, mailer: Mailer) -> Tenancy:
  monkeypatch.setattr(settings, "AUTH_EMAIL_HOOK_SECRET", SECRET)
  monkeypatch.setattr(companies_service, "get_branding", lambda: type("B", (), {"app_name": "Accounted", "app_url": CANONICAL})())
  tenancy.canonical = CANONICAL
  tenancy.brands[BRAND_HOST] = SIFFRA
  return tenancy


def payload(user: dict[str, Any] | None = None, email_data: dict[str, Any] | None = None) -> str:
  data = {
    "token": "123456",
    "token_hash": "hash-1",
    "redirect_to": "https://app.gnubok.se/auth/callback?next=/reset-password",
    "email_action_type": "recovery",
    "site_url": "https://app.gnubok.se",
    **(email_data or {}),
  }
  return json.dumps({"user": {"email": "user@example.se", **(user or {})}, "email_data": {k: v for k, v in data.items() if v is not None}})


async def hook(client: httpx.AsyncClient, raw_body: str, *, bad_signature: bool = False) -> httpx.Response:
  msg_id, timestamp = "msg_1", str(int(time.time()))
  signature = base64.b64encode(hmac.new(KEY, f"{msg_id}.{timestamp}.{raw_body}".encode(), hashlib.sha256).digest()).decode()
  return await client.post(
    "/auth/email-hook",
    content=raw_body.encode(),
    headers={
      "content-type": "application/json",
      "webhook-id": msg_id,
      "webhook-timestamp": timestamp,
      "webhook-signature": "v1,AAAA" if bad_signature else f"v1,{signature}",
    },
  )


class TestEmailHook:
  async def test_returns_500_when_the_hook_secret_is_not_configured(self, client: httpx.AsyncClient, mailer: Mailer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AUTH_EMAIL_HOOK_SECRET", "")
    assert (await hook(client, payload())).status_code == 500
    assert mailer.sent == []

  async def test_returns_401_for_an_invalid_signature(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    assert (await hook(client, payload(), bad_signature=True)).status_code == 401
    assert mailer.sent == []

  async def test_returns_400_for_a_signed_but_malformed_payload(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    assert (await hook(client, "not-json")).status_code == 400
    assert mailer.sent == []

  async def test_sends_canonical_recovery_mail_linking_to_the_originating_host(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    res = await hook(client, payload())
    assert res.status_code == 200
    assert res.json() == {}
    [options] = mailer.sent
    assert options.to == "user@example.se"
    assert options.subject == "Återställ ditt lösenord"
    assert (options.from_name, options.from_address, options.reply_to) == (None, None, None)
    assert options.text is not None
    assert "https://app.gnubok.se/auth/callback?next=%2Freset-password" in options.text
    assert "token_hash=hash-1" in options.text
    assert "type=recovery" in options.text

  async def test_brands_the_mail_from_the_redirect_to_host_and_rides_the_verified_brand_sender(
    self, client: httpx.AsyncClient, mailer: Mailer, tenancy: Tenancy
  ) -> None:
    res = await hook(client, payload(email_data={"email_action_type": "signup", "redirect_to": "https://app.siffra.se/auth/callback"}))
    assert res.status_code == 200
    assert "app.siffra.se" in tenancy.brand_lookups
    [options] = mailer.sent
    assert (options.from_name, options.from_address, options.reply_to) == ("Siffra", "noreply@post.siffra.se", "support@siffra.se")
    assert "Siffra" in options.html
    assert "accounted" not in options.html.lower()
    assert options.text is not None
    assert "https://app.siffra.se/auth/callback?token_hash=hash-1" in options.text
    assert "type=signup" in options.text

  async def test_uses_the_via_fallback_for_a_brand_without_a_verified_sender_domain(self, client: httpx.AsyncClient, mailer: Mailer, tenancy: Tenancy) -> None:
    tenancy.brands[BRAND_HOST] = replace(SIFFRA, sender_domain_status="pending")
    await hook(client, payload(email_data={"email_action_type": "magiclink", "redirect_to": "https://app.siffra.se/auth/callback"}))
    [options] = mailer.sent
    assert options.from_name == "Siffra"
    assert options.from_address is None

  async def test_sends_two_mails_for_a_secure_email_change(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    await hook(
      client,
      payload(
        user={"email": "current@example.se", "new_email": "new@example.se"},
        email_data={
          "email_action_type": "email_change",
          "token_hash": "hash-new-address",
          "token_hash_new": "hash-current-address",
          "redirect_to": "https://app.gnubok.se/auth/callback",
        },
      ),
    )
    first, second = mailer.sent
    assert first.to == "new@example.se"
    assert "token_hash=hash-new-address" in (first.text or "")
    assert second.to == "current@example.se"
    assert "token_hash=hash-current-address" in (second.text or "")

  async def test_sends_the_otp_code_for_reauthentication_without_a_link(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    await hook(client, payload(email_data={"email_action_type": "reauthentication", "token": "424242"}))
    [options] = mailer.sent
    assert options.subject == "Din verifieringskod"
    assert "424242" in (options.text or "")
    assert "token_hash=" not in (options.text or "")

  async def test_builds_the_callback_url_when_redirect_to_points_at_a_plain_path(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    await hook(client, payload(email_data={"email_action_type": "magiclink", "redirect_to": "https://app.gnubok.se/settings/account"}))
    [options] = mailer.sent
    assert "https://app.gnubok.se/auth/callback?next=%2Fsettings%2Faccount" in (options.text or "")
    assert "type=magiclink" in (options.text or "")

  async def test_returns_500_when_the_email_provider_fails_so_the_sender_retries(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    mailer.result = SendEmailResult(success=False, error="provider down")
    assert (await hook(client, payload())).status_code == 500


class TestRedirectDestinations:
  @pytest.mark.parametrize(
    "redirect_to",
    [
      "https://evil.example/auth/callback?next=/reset-password",
      "https://app.siffra.se.evil.example/auth/callback",
      "https://app.siffra.se:8443/auth/callback",
      "https://app.siffra.se@evil.example/auth/callback",
      "https://evil.example@app.siffra.se/auth/callback?next=/x",
      "https://user:pw@app.gnubok.se/auth/callback?next=/x",
      "not a url",
    ],
    ids=["unknown host", "lookalike", "non-default port", "credentials", "credentials on a brand host", "credentials on canonical", "malformed"],
  )
  async def test_links_an_untrusted_destination_to_the_canonical_callback_without_the_requested_path(
    self, client: httpx.AsyncClient, mailer: Mailer, redirect_to: str
  ) -> None:
    assert (await hook(client, payload(email_data={"redirect_to": redirect_to}))).status_code == 200
    [options] = mailer.sent
    text = options.text or ""
    assert "https://app.gnubok.se/auth/callback?token_hash=hash-1&type=recovery" in text
    assert "evil.example" not in text
    assert ":8443" not in text
    assert "next=" not in text
    assert (options.from_name, options.from_address) == (None, None)

  async def test_upgrades_http_on_a_registered_brand_host_to_https_and_drops_the_requested_path(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    await hook(client, payload(email_data={"redirect_to": "http://app.siffra.se/auth/callback?next=/settings"}))
    [options] = mailer.sent
    text = options.text or ""
    assert "https://app.siffra.se/auth/callback?token_hash=hash-1&type=recovery" in text
    assert "http://" not in text
    assert "next=" not in text
    assert options.from_name == "Siffra"

  async def test_keeps_the_requested_path_on_a_registered_brand_host(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    await hook(client, payload(email_data={"redirect_to": "https://app.siffra.se/auth/callback?next=%2Freset-password"}))
    [options] = mailer.sent
    assert "https://app.siffra.se/auth/callback?next=%2Freset-password&token_hash=hash-1" in (options.text or "")
    assert options.from_name == "Siffra"

  async def test_falls_back_to_the_canonical_callback_when_redirect_to_is_missing(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    await hook(client, payload(email_data={"redirect_to": None}))
    [options] = mailer.sent
    assert "https://app.gnubok.se/auth/callback?token_hash=hash-1" in (options.text or "")

  async def test_returns_500_without_sending_when_the_brand_read_fails_after_the_origin_resolved(
    self, client: httpx.AsyncClient, mailer: Mailer, tenancy: Tenancy, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers = [BrandResult(brand=SIFFRA, lookup_failed=False), BrandResult(brand=None, lookup_failed=True)]

    async def flaky(host: str) -> BrandResult:
      return answers.pop(0)

    monkeypatch.setattr(tenancy, "resolve_brand_result_by_host", flaky)
    monkeypatch.setattr(companies_service, "resolve_brand_result_by_host", flaky)
    res = await hook(client, payload(email_data={"redirect_to": "https://app.siffra.se/auth/callback"}))
    assert res.status_code == 500
    assert mailer.sent == []

  async def test_still_sends_canonical_mail_when_the_brand_read_fails_on_the_canonical_origin(
    self, client: httpx.AsyncClient, mailer: Mailer, tenancy: Tenancy
  ) -> None:
    tenancy.lookup_failed_hosts.update({"app.gnubok.se", BRAND_HOST})
    res = await hook(client, payload())
    assert res.status_code == 200
    [options] = mailer.sent
    assert "https://app.gnubok.se/auth/callback?next=%2Freset-password" in (options.text or "")
    assert options.from_name is None

  async def test_returns_500_without_sending_when_the_brand_registry_cannot_be_read(self, client: httpx.AsyncClient, mailer: Mailer, tenancy: Tenancy) -> None:
    tenancy.lookup_failed_hosts.add(BRAND_HOST)
    res = await hook(client, payload(email_data={"redirect_to": "https://app.siffra.se/auth/callback"}))
    assert res.status_code == 500
    assert mailer.sent == []

  async def test_answers_500_for_an_unreadable_brand_before_checking_the_token(
    self, client: httpx.AsyncClient, mailer: Mailer, tenancy: Tenancy, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Not a TS case: the route's order. The brand is settled before the per-action token checks, so a brand row
    # that cannot be read is a 500 (the sender retries) even for a payload that also lacks its token_hash.
    answers = [BrandResult(brand=SIFFRA, lookup_failed=False), BrandResult(brand=None, lookup_failed=True)]

    async def flaky(host: str) -> BrandResult:
      return answers.pop(0)

    monkeypatch.setattr(tenancy, "resolve_brand_result_by_host", flaky)
    monkeypatch.setattr(companies_service, "resolve_brand_result_by_host", flaky)
    res = await hook(client, payload(email_data={"redirect_to": "https://app.siffra.se/auth/callback", "token_hash": None}))
    assert res.status_code == 500
    assert res.json() == {"error": "Origin lookup failed"}
    assert mailer.sent == []
