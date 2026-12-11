"""Ports of src/lib/auth/__tests__/{auth-unavailable,invite-gone,google-oauth,bankid-signer}.test.ts.

google-oauth: the TS stubbed globalThis.fetch; here api.common.fetch.fetch, which fetch_with_timeout looks up at call
time, is replaced. bankid-signer: the TS mocked the service client and the cipher; here the rows are real
bankid_identities and payment_signers rows, encrypted with the real cipher under a test key.
"""

import asyncio
import json
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from api.auth import bankid_signer
from api.auth.auth_unavailable import AUTH_UNAVAILABLE_CODE, api_path_answers_without_session, auth_unavailable_api_response, auth_unavailable_page_response
from api.auth.bankid import encrypt_personal_number, encrypt_personal_number_for_storage, hash_personal_number
from api.auth.google_oauth import GoogleConsentRequest, GoogleOAuthClient, build_google_consent_url, exchange_google_code, refresh_google_access_token
from api.auth.invite_gone import INVITE_GONE_REASONS, invite_gone_reason
from api.common import fetch as fetch_module
from api.common.fetch_with_timeout import FetchWithTimeoutOptions
from api.models.user import User
from api.settings import settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# ── auth-unavailable ─────────────────────────────────────────────────────────────────────────────────────────────


class TestTheAnswerToASessionThatCouldNotBeChecked:
  def test_is_a_503_with_a_wait_for_the_api_in_both_languages_never_cached(self) -> None:
    response = auth_unavailable_api_response(None)
    assert response.status_code == 503
    assert response.headers["retry-after"] == "10"
    assert response.headers["cache-control"] == "no-store"
    body = json.loads(bytes(response.body))
    assert body["error"]["code"] == AUTH_UNAVAILABLE_CODE
    assert "Du är fortfarande inloggad" in body["error"]["message"]
    assert "You are still signed in" in body["error"]["message_en"]

  def test_is_a_page_that_says_the_user_is_still_signed_in_and_reloads_by_itself(self) -> None:
    response = auth_unavailable_page_response(20, "sv")
    assert response.status_code == 503
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["retry-after"] == "20"
    html = bytes(response.body).decode()
    assert '<html lang="sv"' in html
    assert 'http-equiv="refresh" content="20"' in html
    assert "Du är fortfarande inloggad" in html
    assert '<a href="">Ladda om nu</a>' in html
    assert "<script" not in html

  def test_speaks_english_to_an_english_session(self) -> None:
    html = bytes(auth_unavailable_page_response(None, "en").body).decode()
    assert '<html lang="en"' in html
    assert "You are still signed in" in html

  def test_keeps_the_wait_between_5_seconds_and_a_minute(self) -> None:
    assert auth_unavailable_api_response(0).headers["retry-after"] == "5"
    assert auth_unavailable_api_response(1.2).headers["retry-after"] == "5"
    assert auth_unavailable_api_response(600).headers["retry-after"] == "60"

  def test_lets_only_the_sign_in_and_sign_out_routes_answer_without_a_checked_session(self) -> None:
    for path in (
      "/api/auth/login",
      "/api/auth/logout",
      "/api/auth/otp",
      "/api/auth/signup",
      "/api/auth/password-reset",
      "/api/extensions/ext/tic/bankid/collect",
      "/api/attest/abc/approve",
      "/api/signera/abc",
      "/api/verifiera",
    ):
      assert api_path_answers_without_session(path), path
    for path in ("/api/auth/session-token", "/api/auth/me", "/api/auth/heartbeat", "/api/auth/login/extra", "/api/invoices"):
      assert not api_path_answers_without_session(path), path


# ── invite-gone ──────────────────────────────────────────────────────────────────────────────────────────────────


class TestInviteGoneReason:
  def test_reads_each_known_reason_off_a_410_body(self) -> None:
    for reason in INVITE_GONE_REASONS:
      assert invite_gone_reason({"error": "x", "reason": reason}) == reason

  def test_answers_none_for_a_body_without_a_reason_an_unknown_reason_or_no_body(self) -> None:
    assert invite_gone_reason({"error": "Inbjudan hittades inte eller är ogiltig."}) is None
    assert invite_gone_reason({"reason": "something_else"}) is None
    assert invite_gone_reason(None) is None
    assert invite_gone_reason("410") is None


# ── google-oauth ─────────────────────────────────────────────────────────────────────────────────────────────────

CLIENT = GoogleOAuthClient(client_id="client-id", client_secret="client-secret", redirect_uri="https://app.example.test/api/extensions/ext/x/oauth/callback")


@pytest.fixture
def fetch_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
  calls: list[tuple[str, dict[str, Any]]] = []

  async def fetch(url: str, init: dict[str, Any]) -> httpx.Response:
    calls.append((url, init))
    return httpx.Response(200, content=b"{}")

  monkeypatch.setattr(fetch_module, "fetch", fetch)
  return calls


def options(timeout_ms: int = 1000, description: str = "x") -> FetchWithTimeoutOptions:
  return FetchWithTimeoutOptions(timeout_ms=timeout_ms, description=description)


class TestBuildGoogleConsentUrl:
  def test_asks_for_an_offline_grant_with_explicit_consent_and_exactly_the_given_scope(self) -> None:
    url = urlsplit(build_google_consent_url(CLIENT, GoogleConsentRequest(scope="scope-a scope-b", state="st")))
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://accounts.google.com/o/oauth2/v2/auth"
    assert dict(parse_qsl(url.query)) == {
      "client_id": "client-id",
      "redirect_uri": CLIENT.redirect_uri,
      "response_type": "code",
      "scope": "scope-a scope-b",
      "access_type": "offline",
      "prompt": "consent",
      "state": "st",
    }

  def test_adds_scope_inheritance_and_pkce_only_when_asked(self) -> None:
    url = build_google_consent_url(CLIENT, GoogleConsentRequest(scope="s", state="st", include_granted_scopes=True, code_challenge="ch"))
    params = dict(parse_qsl(urlsplit(url).query))
    assert params["include_granted_scopes"] == "true"
    assert params["code_challenge"] == "ch"
    assert params["code_challenge_method"] == "S256"


@pytest.mark.asyncio
class TestTokenRequests:
  async def test_posts_the_code_exchange_form_encoded_to_the_token_endpoint_verifier_included(self, fetch_calls: list[Any]) -> None:
    await exchange_google_code(CLIENT, "the-code", options(), code_verifier="ver")
    url, init = fetch_calls[0]
    assert url == "https://oauth2.googleapis.com/token"
    assert init["method"] == "POST"
    assert init["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert dict(parse_qsl(init["body"])) == {
      "code": "the-code",
      "client_id": "client-id",
      "client_secret": "client-secret",
      "redirect_uri": CLIENT.redirect_uri,
      "grant_type": "authorization_code",
      "code_verifier": "ver",
    }

  async def test_sends_no_verifier_without_one(self, fetch_calls: list[Any]) -> None:
    await exchange_google_code(CLIENT, "the-code", options(), code_verifier=None)
    assert "code_verifier" not in dict(parse_qsl(fetch_calls[0][1]["body"]))

  async def test_posts_the_refresh_with_the_token_in_the_body_never_the_url(self, fetch_calls: list[Any]) -> None:
    await refresh_google_access_token(CLIENT, "refresh-secret", options())
    url, init = fetch_calls[0]
    assert "refresh-secret" not in url
    assert dict(parse_qsl(init["body"])) == {
      "refresh_token": "refresh-secret",
      "client_id": "client-id",
      "client_secret": "client-secret",
      "grant_type": "refresh_token",
    }

  async def test_names_the_call_when_the_deadline_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def hanging(url: str, init: dict[str, Any]) -> httpx.Response:
      rejected: asyncio.Future[httpx.Response] = asyncio.get_running_loop().create_future()

      def abort() -> None:
        if not rejected.done():
          error = Exception("aborted")
          error.name = "TimeoutError"  # type: ignore[attr-defined]
          rejected.set_exception(error)

      init["signal"].add_event_listener(abort)
      return await rejected

    monkeypatch.setattr(fetch_module, "fetch", hanging)
    with pytest.raises(Exception, match="Gmail token refresh timed out after 10ms"):
      await refresh_google_access_token(CLIENT, "rt", options(10, "Gmail token refresh"))

  async def test_hands_back_googles_answer_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
    answer = httpx.Response(400, content=b'{"error":"invalid_grant"}')

    async def fetch(url: str, init: dict[str, Any]) -> httpx.Response:
      return answer

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    assert await refresh_google_access_token(CLIENT, "rt", options()) is answer


# ── bankid-signer ────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def bankid_key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "a" * 64)


@pytest.mark.asyncio
@pytest.mark.usefixtures("bankid_key")
class TestTheSignerOnFile:
  async def test_is_the_bankid_login_first_else_the_remembered_number_else_nothing(self, session: AsyncSession, user: User) -> None:
    assert await bankid_signer.signer_personal_number_on_file(session, user.id) is None
    assert await bankid_signer.has_signer_on_file(session, user.id) is False

    await session.execute(
      text("INSERT INTO payment_signers (user_id, personal_number_enc) VALUES (:u, :enc)"),
      {"u": user.id, "enc": encrypt_personal_number_for_storage("198001019879")},
    )
    assert await bankid_signer.signer_personal_number_on_file(session, user.id) == "198001019879"
    assert await bankid_signer.has_signer_on_file(session, user.id) is True

    await session.execute(
      text("INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc) VALUES (:u, :h, :enc)"),
      {"u": user.id, "h": hash_personal_number("199001012385"), "enc": encrypt_personal_number("199001012385")},
    )
    assert await bankid_signer.signer_personal_number_on_file(session, user.id) == "199001012385"

  async def test_remembers_a_valid_typed_number_encrypted_and_ignores_an_invalid_one(self, session: AsyncSession, user: User) -> None:
    await bankid_signer.remember_signer_personal_number(session, user.id, "800101-9879")
    stored = (await session.execute(text("SELECT personal_number_enc FROM payment_signers WHERE user_id = :u"), {"u": user.id})).scalar_one()
    assert "198001019879" not in stored
    assert await bankid_signer.remembered_signer_personal_number(session, user.id) == "198001019879"

    await session.execute(text("DELETE FROM payment_signers WHERE user_id = :u"), {"u": user.id})
    await bankid_signer.remember_signer_personal_number(session, user.id, "not-a-number")
    assert (await session.execute(text("SELECT count(*) FROM payment_signers WHERE user_id = :u"), {"u": user.id})).scalar_one() == 0
