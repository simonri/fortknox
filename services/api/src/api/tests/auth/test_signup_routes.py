"""Accounted's src/app/api/auth/signup/__tests__/route.test.ts and password-reset/__tests__/route.test.ts against
POST /auth/signup and POST /auth/password-reset, over the real app.

GoTrue's signUp is the in-memory identity provider (Auth0's /dbconnections/signup in production); its
resetPasswordForEmail is the provider's password-change ticket plus the recovery mail the API sends (the email
service a recorder); evaluateBrandSignupGate is a recorder where the TS mocked it; tenancy's
resolveBrandResultByHost is the double with app.testbrand.example registered. "Forwards the captcha token" becomes
"verifies it with Cloudflare before calling the provider" (Auth0 verifies none), with siteverify as a recorder.
"""

import re
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from api.auth import rate_limit_http, turnstile
from api.auth import signup as signup_module
from api.auth.brand_signup_gate import BrandSignupGateResult
from api.auth.identity import IdentityError, InMemoryIdentityProvider
from api.companies import service as companies_service
from api.companies.service import BrandResult
from api.mailer.service import SendEmailResult
from api.settings import settings
from api.tests.auth.mail_doubles import Mailer
from api.tests.auth.tenancy_doubles import Tenancy, make_brand

pytestmark = pytest.mark.asyncio

VALID = {"email": "kund@example.com", "password": "Str0ng!Pass"}


class Gate:
  def __init__(self) -> None:
    self.result = BrandSignupGateResult(allowed=True, brand=None, via="no_brand")
    self.calls: list[dict[str, Any]] = []

  async def __call__(self, session: Any, *, host: str | None, email: str, invite_token: str | None = None) -> BrandSignupGateResult:
    self.calls.append({"host": host, "email": email, "invite_token": invite_token})
    return self.result


class Captcha:
  def __init__(self) -> None:
    self.forms: list[dict[str, str]] = []
    self.answer: dict[str, Any] = {"success": True}

  async def __call__(self, form: dict[str, str]) -> dict[str, Any]:
    self.forms.append(form)
    return self.answer


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> Gate:
  recorder = Gate()
  monkeypatch.setattr(signup_module, "evaluate_brand_signup_gate", recorder)
  return recorder


@pytest.fixture
def captcha(monkeypatch: pytest.MonkeyPatch) -> Captcha:
  recorder = Captcha()
  monkeypatch.setattr(turnstile, "siteverify", recorder)
  monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "")
  return recorder


@pytest.fixture(autouse=True)
def env(tenancy: Tenancy, idp: InMemoryIdentityProvider, captcha: Captcha) -> Tenancy:
  tenancy.canonical = "https://app.accounted.se"
  tenancy.brands["app.testbrand.example"] = make_brand(domain="app.testbrand.example")
  return tenancy


async def post(client: httpx.AsyncClient, path: str, body: dict[str, Any], headers: dict[str, str] | None = None) -> httpx.Response:
  return await client.post(path, json=body, headers=headers or {})


class TestSignup:
  async def test_400s_on_invalid_body(self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider) -> None:
    res = await post(client, "/auth/signup", {"email": "not-an-email", "password": "x"})
    assert res.status_code == 400
    assert idp.calls_to("signup") == []

  async def test_403s_with_signup_not_allowed_when_the_gate_blocks(self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider) -> None:
    gate.result = BrandSignupGateResult(allowed=False, brand=make_brand())
    res = await post(client, "/auth/signup", VALID, {"host": "app.testbrand.example"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "signup_not_allowed"
    assert idp.calls_to("signup") == []

  async def test_503s_when_the_brand_lookup_errors_without_creating_an_account(
    self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider
  ) -> None:
    gate.result = BrandSignupGateResult(allowed=False, brand=None, lookup_failed=True)
    res = await post(client, "/auth/signup", VALID, {"host": "app.testbrand.example"})
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "brand_lookup_failed"
    assert idp.calls_to("signup") == []

  async def test_feeds_the_gate_the_forwarded_host_normalized_email_and_invite_cookie(self, client: httpx.AsyncClient, gate: Gate) -> None:
    await post(
      client,
      "/auth/signup",
      {**VALID, "email": "  Kund@Example.COM "},
      {"host": "internal", "x-forwarded-host": "app.testbrand.example", "cookie": "gnubok-invite-token=gnubok_inv_x"},
    )
    assert gate.calls == [{"host": "app.testbrand.example", "email": "kund@example.com", "invite_token": "gnubok_inv_x"}]

  async def test_feeds_the_gate_the_body_s_invite_token_from_a_cross_origin_page(self, client: httpx.AsyncClient, gate: Gate) -> None:
    # Fortknox: the register page sends the cookie's value, since a cross-origin fetch carries no cookies.
    await post(client, "/auth/signup", {**VALID, "invite_token": "gnubok_inv_body"}, {"host": "app.testbrand.example"})
    await post(
      client,
      "/auth/signup",
      {**VALID, "invite_token": "gnubok_inv_body"},
      {"host": "app.testbrand.example", "cookie": "gnubok-invite-token=gnubok_inv_cookie"},
    )
    await post(client, "/auth/signup", {**VALID, "invite_token": None}, {"host": "app.testbrand.example", "cookie": "gnubok-invite-token=gnubok_inv_cookie"})
    assert [call["invite_token"] for call in gate.calls] == ["gnubok_inv_body", "gnubok_inv_body", "gnubok_inv_cookie"]

  async def test_signs_up_with_a_confirmation_callback_on_the_originating_host(
    self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider
  ) -> None:
    res = await post(client, "/auth/signup", VALID, {"x-forwarded-host": "app.testbrand.example", "x-forwarded-proto": "https"})
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "confirmation_sent"
    assert idp.calls_to("signup") == [("kund@example.com", {"password": "Str0ng!Pass", "redirect_to": "https://app.testbrand.example/auth/callback"})]

  async def test_verifies_the_captcha_token_and_forwards_a_safe_next_path(
    self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider, captcha: Captcha, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "turnstile-secret")
    await post(client, "/auth/signup", {**VALID, "captchaToken": "tok", "next": "/api/mcp-oauth/authorize?x=1"}, {"host": "app.accounted.se"})
    assert [(form["secret"], form["response"]) for form in captcha.forms] == [("turnstile-secret", "tok")]
    [(_, args)] = idp.calls_to("signup")
    assert args["redirect_to"] == "https://app.accounted.se/auth/callback?next=" + quote("/api/mcp-oauth/authorize?x=1", safe="")
    # A refused token never reaches the provider, with GoTrue's code.
    captcha.answer = {"success": False, "error-codes": ["invalid-input-response"]}
    res = await post(client, "/auth/signup", {**VALID, "email": "ny@example.com", "captchaToken": "bad"}, {"host": "app.accounted.se"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "captcha_failed"
    assert len(idp.calls_to("signup")) == 1

  async def test_drops_an_unsafe_next_path_instead_of_forwarding_it(self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider) -> None:
    await post(client, "/auth/signup", {**VALID, "next": "https://evil.example.com/phish"}, {"host": "app.accounted.se"})
    [(_, args)] = idp.calls_to("signup")
    assert args["redirect_to"] == "https://app.accounted.se/auth/callback"

  async def test_maps_a_provider_error_to_the_canonical_envelope(self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider) -> None:
    idp.fail["signup"] = IdentityError("Password is too weak", code="weak_password", status=422)
    res = await post(client, "/auth/signup", VALID, {"host": "app.accounted.se"})
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "weak_password"
    assert res.json()["error"]["message"]

  async def test_reports_duplicate_for_the_existing_account_answer(self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider) -> None:
    idp.add_user("auth0|existing", "kund@example.com")
    res = await post(client, "/auth/signup", VALID, {"host": "app.accounted.se"})
    assert res.json()["data"]["status"] == "duplicate"

  async def test_reports_session_for_auto_confirmed_signups(self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider) -> None:
    idp.signup_status = "session"
    res = await post(client, "/auth/signup", VALID, {"host": "app.accounted.se"})
    assert res.json()["data"]["status"] == "session"


class Acceptances:
  """workspace's recordSignupAcceptances, a recorder in place of its stub as the TS mocked the service client's
  legal_acceptances upsert."""

  def __init__(self) -> None:
    self.user_ids: list[Any] = []
    self.fail: BaseException | None = None

  async def __call__(self, session: Any, user_id: Any) -> bool:
    self.user_ids.append(user_id)
    if self.fail is not None:
      raise self.fail
    return True


@pytest.fixture
def acceptances(monkeypatch: pytest.MonkeyPatch) -> Acceptances:
  recorder = Acceptances()
  monkeypatch.setattr(signup_module, "record_signup_acceptances", recorder)
  return recorder


class TestSignupAcceptance:
  """route.test.ts 'acceptance of the terms at signup'. The rows themselves (every accepted document at its current
  version, company_id null, method 'signup') are workspace's to write; the route hands it the new account."""

  async def test_records_the_acceptance_for_a_new_account(
    self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider, acceptances: Acceptances, session: Any
  ) -> None:
    from sqlalchemy import text

    res = await post(client, "/auth/signup", VALID, {"host": "app.accounted.se"})
    assert res.status_code == 200
    [user_id] = acceptances.user_ids
    [sub] = [u.sub for u in idp.users.values() if u.email == VALID["email"]]
    row = (await session.execute(text("SELECT id, email FROM users WHERE auth0_sub = :s"), {"s": sub})).one()
    assert (row.id, row.email) == (user_id, VALID["email"])

  async def test_records_nothing_for_the_duplicate_which_created_no_account(
    self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider, acceptances: Acceptances
  ) -> None:
    idp.add_user("auth0|existing", VALID["email"])
    res = await post(client, "/auth/signup", VALID, {"host": "app.accounted.se"})
    assert res.json()["data"]["status"] == "duplicate"
    assert acceptances.user_ids == []

  async def test_records_nothing_when_the_provider_refuses_the_signup(
    self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider, acceptances: Acceptances
  ) -> None:
    idp.fail["signup"] = IdentityError("weak", code="weak_password", status=422)
    res = await post(client, "/auth/signup", VALID, {"host": "app.accounted.se"})
    assert res.status_code == 422
    assert acceptances.user_ids == []

  async def test_still_answers_the_signup_when_the_acceptance_cannot_be_stored(
    self, client: httpx.AsyncClient, gate: Gate, idp: InMemoryIdentityProvider, acceptances: Acceptances
  ) -> None:
    acceptances.fail = RuntimeError("down")
    res = await post(client, "/auth/signup", VALID, {"host": "app.accounted.se"})
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "confirmation_sent"


class RecoveryWindow:
  """The per-address recovery-mail stamp on the test Redis, under a fresh key prefix per test."""

  def __init__(self, prefix: str) -> None:
    self.prefix = prefix

  async def keys(self) -> list[str]:
    redis = rate_limit_http.get_redis()
    assert redis is not None
    return [key async for key in redis.scan_iter(f"{self.prefix}:*")]


def recovery_link(options: Any) -> str:
  [link] = re.findall(r"https://\S+/auth/callback\?\S+", options.text or "")
  return link


class TestPasswordReset:
  """The TS asserted resetPasswordForEmail's redirectTo; in Fortknox that is the link of the mail the API sends (the
  resolved host's /auth/callback carrying Auth0's password-change ticket) and the ticket's landing on that host."""

  @pytest.fixture(autouse=True)
  def canonical(self, tenancy: Tenancy, idp: InMemoryIdentityProvider) -> None:
    tenancy.canonical = "https://app.accounted.test"
    idp.add_user("auth0|kund", "kund@example.com")

  @pytest.fixture(autouse=True)
  def window(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[RecoveryWindow]:
    rate_limit_http.reset_for_tests()
    prefix = f"test-recovery-{uuid4().hex}"
    monkeypatch.setattr(signup_module, "RECOVERY_MAIL_KEY_PREFIX", prefix)
    yield RecoveryWindow(prefix)
    rate_limit_http.reset_for_tests()

  async def test_400s_on_invalid_body(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, mailer: Mailer) -> None:
    res = await post(client, "/auth/password-reset", {"email": "not-an-email"})
    assert res.status_code == 400
    assert idp.calls_to("create_password_reset_ticket") == []
    assert mailer.sent == []

  async def test_sends_the_recovery_callback_on_a_registered_brand_host(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, captcha: Captcha, mailer: Mailer, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", "turnstile-secret")
    res = await post(
      client, "/auth/password-reset", {"email": "  Kund@Example.COM ", "captchaToken": "tok"}, {"host": "internal", "x-forwarded-host": "app.testbrand.example"}
    )
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "sent"
    assert idp.calls_to("create_password_reset_ticket") == [("auth0|kund", {"result_url": "https://app.testbrand.example/login"})]
    [options] = mailer.sent
    assert options.to == "kund@example.com"
    link = recovery_link(options)
    assert link.startswith("https://app.testbrand.example/auth/callback?next=%2Freset-password&token_hash=ticket-")
    assert link.endswith("&type=recovery")
    assert [form["response"] for form in captcha.forms] == ["tok"]

  async def test_falls_back_to_the_canonical_callback_for_an_unregistered_host(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, mailer: Mailer
  ) -> None:
    await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "attacker.test"})
    assert idp.calls_to("create_password_reset_ticket") == [("auth0|kund", {"result_url": "https://app.accounted.test/login"})]
    [options] = mailer.sent
    assert recovery_link(options).startswith("https://app.accounted.test/auth/callback?next=%2Freset-password&token_hash=ticket-")

  async def test_503s_when_the_brand_lookup_errors_without_calling_the_provider(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, tenancy: Tenancy, mailer: Mailer
  ) -> None:
    tenancy.lookup_failed_hosts.add("app.testbrand.example")
    res = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.testbrand.example"})
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "brand_lookup_failed"
    assert idp.calls_to("create_password_reset_ticket") == []
    assert mailer.sent == []

  async def test_maps_a_provider_error_to_the_canonical_envelope_with_its_status(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, mailer: Mailer
  ) -> None:
    idp.fail["create_password_reset_ticket"] = IdentityError("rate limit", code="over_email_send_rate_limit", status=429)
    res = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.accounted.test"})
    assert res.status_code == 429
    assert res.json()["error"]["code"] == "over_email_send_rate_limit"
    assert res.json()["error"]["message"]
    assert mailer.sent == []

  # Not TS cases: what GoTrue did inside resetPasswordForEmail, which the API now does itself.

  async def test_answers_sent_without_a_ticket_or_mail_for_an_unknown_address(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, mailer: Mailer, window: RecoveryWindow
  ) -> None:
    res = await post(client, "/auth/password-reset", {"email": "okand@example.com"}, {"host": "app.accounted.test"})
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "sent"
    assert idp.calls_to("create_password_reset_ticket") == []
    assert mailer.sent == []
    assert await window.keys() == []

  async def test_refuses_a_second_recovery_mail_within_the_minute_with_gotrue_s_code(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, mailer: Mailer, window: RecoveryWindow, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # GoTrue measured 60 s from recovery_sent_at, not a clock-aligned window: a second request 1 s later that crosses
    # a minute boundary (12:00:59.9 then 12:01:00.9) is still refused.
    minute = 1_800_000_000 - 1_800_000_000 % 60
    monkeypatch.setattr(time, "time", lambda: minute + 59.9)
    first = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.accounted.test"})
    monkeypatch.setattr(time, "time", lambda: minute + 60.9)
    res = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.accounted.test"})
    assert first.status_code == 200
    assert res.status_code == 429
    assert res.json()["error"]["code"] == "over_email_send_rate_limit"
    assert res.json()["error"]["message"]
    assert len(idp.calls_to("create_password_reset_ticket")) == 1
    assert len(mailer.sent) == 1
    [key] = await window.keys()
    assert "kund@example.com" not in key
    redis = rate_limit_http.get_redis()
    assert redis is not None
    assert 0 < await redis.pttl(key) <= 60_000

  async def test_allows_a_retry_after_a_failed_send(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, mailer: Mailer, window: RecoveryWindow
  ) -> None:
    # GoTrue stamped recovery_sent_at only once the mail went out: a failed send leaves the address free to retry.
    mailer.result = SendEmailResult(success=False, error="smtp down")
    failed = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.accounted.test"})
    assert failed.status_code == 500
    assert await window.keys() == []
    mailer.result = SendEmailResult(success=True, message_id="msg-2")
    retry = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.accounted.test"})
    assert retry.status_code == 200
    assert len(mailer.sent) == 2
    assert len(await window.keys()) == 1

  async def test_allows_a_retry_after_a_failed_ticket(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, mailer: Mailer, window: RecoveryWindow
  ) -> None:
    idp.fail["create_password_reset_ticket"] = IdentityError("boom", code="unexpected_failure", status=500)
    failed = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.accounted.test"})
    assert failed.status_code == 500
    del idp.fail["create_password_reset_ticket"]
    retry = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.accounted.test"})
    assert retry.status_code == 200
    assert len(mailer.sent) == 1

  async def test_names_a_linked_email_identity_behind_a_google_primary(self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, mailer: Mailer) -> None:
    from api.auth.identity import Identity

    idp.users.clear()
    idp.add_user(
      "google-oauth2|1",
      "kund@example.com",
      identities=[Identity(provider="google-oauth2", user_id="1"), Identity(provider="email", user_id="db-7", email="kund@example.com")],
    )
    await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.accounted.test"})
    assert idp.calls_to("create_password_reset_ticket") == [("google-oauth2|1", {"result_url": "https://app.accounted.test/login", "identity": "db-7"})]
    assert len(mailer.sent) == 1

  async def test_answers_500_when_the_recovery_mail_cannot_be_sent(self, client: httpx.AsyncClient, mailer: Mailer) -> None:
    mailer.result = SendEmailResult(success=False, error="smtp down")
    res = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.accounted.test"})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "unexpected_failure"

  async def test_503s_when_the_brand_read_fails_after_the_redirect_resolved(
    self, client: httpx.AsyncClient, idp: InMemoryIdentityProvider, tenancy: Tenancy, mailer: Mailer, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failing(host: str) -> BrandResult:
      return BrandResult(brand=None, lookup_failed=True)

    monkeypatch.setattr(companies_service, "resolve_brand_result_by_host", failing)
    res = await post(client, "/auth/password-reset", {"email": "kund@example.com"}, {"host": "app.testbrand.example"})
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "brand_lookup_failed"
    assert idp.calls_to("create_password_reset_ticket") == []
    assert mailer.sent == []


class TestAuth0SignupAnswers:
  """Auth0's /dbconnections/signup refusals in GoTrue's vocabulary (api.auth.identity._auth0_signup_error)."""

  async def test_maps_the_existing_account_answer_to_duplicate_and_policy_and_rate_refusals_to_gotrue_codes(self) -> None:
    from api.auth.identity import _auth0_signup_error

    duplicate = httpx.Response(400, json={"name": "BadRequestError", "code": "invalid_signup", "description": "Invalid sign up", "statusCode": 400})
    assert _auth0_signup_error(duplicate) is None
    assert _auth0_signup_error(httpx.Response(400, json={"code": "user_exists", "description": "The user already exists."})) is None
    weak = _auth0_signup_error(httpx.Response(400, json={"name": "PasswordStrengthError", "code": "invalid_password", "description": "Password is too weak"}))
    assert weak is not None and (weak.code, weak.status) == ("weak_password", 422)
    limited = _auth0_signup_error(httpx.Response(429, json={"code": "too_many_attempts", "description": "Too many requests"}))
    assert limited is not None and (limited.code, limited.status) == ("over_request_rate_limit", 429)
    invalid = _auth0_signup_error(httpx.Response(400, json={"code": "bad.email", "description": "Invalid email"}))
    assert invalid is not None and invalid.code == "email_address_invalid"

  async def test_names_the_new_account_from_auth0_s_signup_answer(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.auth.identity import Auth0ManagementProvider, SignupOutcome

    provider = Auth0ManagementProvider("tenant.example", "id", "secret")
    answers = iter(
      [httpx.Response(200, json={"_id": "abc123", "email": "kund@example.com", "email_verified": False}), httpx.Response(400, json={"code": "invalid_signup"})]
    )

    async def authentication(path: str, body: dict[str, Any]) -> httpx.Response:
      return next(answers)

    monkeypatch.setattr(provider, "_authentication", authentication)
    assert await provider.signup("kund@example.com", "x", redirect_to="/") == SignupOutcome("confirmation_sent", "auth0|abc123")
    assert await provider.signup("kund@example.com", "x", redirect_to="/") == SignupOutcome("duplicate")
