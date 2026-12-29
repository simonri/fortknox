"""Port of src/extensions/general/mail/lib/__tests__/google-oauth.test.ts.

The consent request asks for exactly the scope declared in the Google Cloud Console: Google's restricted-scope review matches the
`scope` parameter string for string, and bounced the first submission because the URL also carried `openid email`."""

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from api.auth.google_oauth import GoogleOAuthClient
from api.auth.google_revoke import GoogleRevocationResult, revoke_google_token
from api.common.fetch_with_timeout import FetchTimeoutError
from api.mail.google_oauth import (
  GMAIL_READONLY_SCOPE,
  MailTokenRefreshError,
  build_authorization_url,
  exchange_code_for_tokens,
  google_mail_client,
  lacks_gmail_scope,
  refresh_access_token,
)
from api.settings import settings
from api.tests.import_export.backup_wire import Wire, answer

CLIENT = GoogleOAuthClient("client-id", "client-secret", "https://app.example/extensions/ext/mail/oauth/callback")
USERINFO = "https://www.googleapis.com/auth/userinfo.email"


def params_of(url: str) -> dict[str, list[str]]:
  return parse_qs(urlsplit(url).query)


class TestBuildAuthorizationUrl:
  def test_requests_gmail_readonly_and_no_other_scope(self) -> None:
    assert params_of(build_authorization_url(CLIENT, "state-token"))["scope"] == [GMAIL_READONLY_SCOPE]

  def test_asks_for_an_offline_grant_with_explicit_consent_and_no_scope_inheritance(self) -> None:
    url = build_authorization_url(CLIENT, "state-token")
    assert url.split("?")[0] == "https://accounts.google.com/o/oauth2/v2/auth"
    params = params_of(url)
    assert (params["access_type"], params["prompt"], params["response_type"]) == (["offline"], ["consent"], ["code"])
    assert (params["state"], params["redirect_uri"]) == (["state-token"], [CLIENT.redirect_uri])
    assert "include_granted_scopes" not in params

  def test_adds_the_s256_challenge_and_leaves_the_reviewed_scope_untouched(self) -> None:
    params = params_of(build_authorization_url(CLIENT, "state-token", "challenge-abc"))
    assert (params["code_challenge"], params["code_challenge_method"]) == (["challenge-abc"], ["S256"])
    assert params["scope"] == [GMAIL_READONLY_SCOPE]

  def test_sends_no_pkce_parameters_without_a_challenge(self) -> None:
    assert not {"code_challenge", "code_challenge_method"} & params_of(build_authorization_url(CLIENT, "state-token")).keys()

  def test_the_client_is_the_mailboxes_own_with_the_registered_redirect(self, mail_settings: pytest.MonkeyPatch) -> None:
    assert google_mail_client("https://app.example") == CLIENT
    mail_settings.setattr(settings, "GOOGLE_MAIL_CLIENT_SECRET", "")
    with pytest.raises(RuntimeError, match="Gmail is not configured"):
      google_mail_client("https://app.example")


@pytest.mark.asyncio
class TestExchangeCodeForTokens:
  async def test_sends_the_pkce_verifier_when_the_flow_has_one_and_none_otherwise(self, wire: Wire) -> None:
    wire.always(lambda: answer({"access_token": "at", "refresh_token": "rt", "scope": GMAIL_READONLY_SCOPE}))
    await exchange_code_for_tokens(CLIENT, "auth-code", "the-verifier")
    await exchange_code_for_tokens(CLIENT, "auth-code")
    assert wire.form(0)["code_verifier"] == "the-verifier"
    assert "code_verifier" not in wire.form(1)

  async def test_returns_the_tokens_and_granted_scopes_without_needing_an_id_token(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": GMAIL_READONLY_SCOPE}))
    tokens = await exchange_code_for_tokens(CLIENT, "auth-code")
    assert (tokens.access_token, tokens.refresh_token, tokens.scopes) == ("at", "rt", [GMAIL_READONLY_SCOPE])

  async def test_reports_a_grant_without_a_refresh_token_as_none_so_the_callback_can_say_why(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "at", "expires_in": 3600, "scope": GMAIL_READONLY_SCOPE}))
    tokens = await exchange_code_for_tokens(CLIENT, "auth-code")
    assert (tokens.access_token, tokens.refresh_token) == ("at", None)

  async def test_still_raises_when_google_refuses_the_code(self, wire: Wire) -> None:
    wire.answers(answer({"error": "invalid_grant", "error_description": "Bad Request"}, 400))
    with pytest.raises(RuntimeError, match="Bad Request"):
      await exchange_code_for_tokens(CLIENT, "auth-code")

  @pytest.mark.parametrize(("error", "permanent"), [("invalid_grant", True), ("server_error", False)])
  async def test_only_invalid_grant_is_a_dead_grant(self, wire: Wire, error: str, permanent: bool) -> None:
    wire.answers(answer({"error": error}, 400))
    with pytest.raises(MailTokenRefreshError) as refused:
      await refresh_access_token(CLIENT, "rt")
    assert refused.value.permanent is permanent


class TestLacksGmailScope:
  def test_is_true_only_for_a_stated_scope_list_that_leaves_gmail_out(self) -> None:
    assert lacks_gmail_scope(["openid", USERINFO]) is True

  def test_keeps_a_grant_that_carries_gmail_readonly_alone_or_with_others(self) -> None:
    assert lacks_gmail_scope([GMAIL_READONLY_SCOPE]) is False
    assert lacks_gmail_scope(["openid", GMAIL_READONLY_SCOPE, USERINFO]) is False

  def test_never_reads_an_unstated_scope_list_as_a_missing_scope(self) -> None:
    # RFC 6749 5.1: an omitted scope is the scope requested.
    assert lacks_gmail_scope([]) is False
    assert lacks_gmail_scope(None) is False


@pytest.mark.asyncio
class TestRevokeGoogleToken:
  async def test_posts_the_token_form_encoded_to_the_revoke_endpoint_never_in_the_url(self, wire: Wire) -> None:
    wire.answers(answer({}))
    assert await revoke_google_token("refresh-secret") == GoogleRevocationResult("revoked", 200, None)
    assert wire.urls() == ["https://oauth2.googleapis.com/revoke"]
    assert wire.requests[0].method == "POST"
    assert wire.headers("content-type") == ["application/x-www-form-urlencoded"]
    assert wire.requests[0].content == b"token=refresh-secret"

  async def test_reads_invalid_token_as_a_grant_google_no_longer_has(self, wire: Wire) -> None:
    wire.answers(answer({"error": "invalid_token", "error_description": "Token expired or revoked"}, 400))
    assert await revoke_google_token("t") == GoogleRevocationResult("already_invalid", 400, "invalid_token")

  async def test_reports_any_other_answer_as_not_confirmed(self, wire: Wire) -> None:
    wire.answers(httpx.Response(503, text="not json"))
    assert await revoke_google_token("t") == GoogleRevocationResult("failed", 503, None)

  async def test_never_raises_on_a_timeout_and_never_carries_the_token_into_the_error(self, wire: Wire) -> None:
    wire.answers(FetchTimeoutError("aborted refresh-secret"))
    assert await revoke_google_token("refresh-secret") == GoogleRevocationResult("failed", None, "TimeoutError")
