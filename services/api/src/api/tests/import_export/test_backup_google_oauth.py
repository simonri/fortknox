"""Port of src/extensions/general/cloud-backup/lib/__tests__/google-oauth.test.ts and google-revoke.test.ts."""

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from api.auth.google_oauth import GoogleOAuthClient
from api.backup.cloud_provider import CloudGrant, CloudScopeMissingError
from api.backup.google_oauth import (
  GoogleTokenRefreshError,
  build_authorization_url,
  exchange_code_for_tokens,
  google_oauth_client,
  lacks_drive_scope,
  refresh_access_token,
  revoke_token,
)
from api.backup.google_provider import google_drive_provider
from api.settings import settings
from api.tests.import_export.backup_wire import Wire, answer

DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
EMAIL_ONLY = "openid https://www.googleapis.com/auth/userinfo.email"
ORIGIN = "http://localhost:3000"
CLIENT = GoogleOAuthClient("test-client-id", "test-client-secret", f"{ORIGIN}/extensions/ext/cloud-backup/oauth/callback")


@pytest.fixture(autouse=True)
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
  monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-client-id")
  monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "test-client-secret")
  return Wire(monkeypatch)


class TestClient:
  def test_the_redirect_goes_to_the_origin(self) -> None:
    assert google_oauth_client(ORIGIN) == CLIENT

  def test_refuses_without_the_credentials(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "")
    with pytest.raises(RuntimeError, match="GOOGLE_CLIENT_ID"):
      google_oauth_client(ORIGIN)

  def test_the_consent_url_asks_for_drive_offline_with_consent(self) -> None:
    url = urlsplit(build_authorization_url(CLIENT, "abc123state"))
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://accounts.google.com/o/oauth2/v2/auth"
    query = parse_qs(url.query)
    assert (query["access_type"], query["prompt"], query["state"]) == (["offline"], ["consent"], ["abc123state"])
    assert DRIVE_FILE in query["scope"][0].split(" ")


@pytest.mark.asyncio
class TestExchange:
  async def test_posts_the_code_as_a_form(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "at", "refresh_token": "rt", "expires_in": 3600}))
    assert (await exchange_code_for_tokens(CLIENT, "auth-code"))["refresh_token"] == "rt"
    assert (wire.urls(), wire.requests[0].method) == (["https://oauth2.googleapis.com/token"], "POST")
    assert wire.form(0)["grant_type"] == "authorization_code"
    assert wire.form(0)["code"] == "auth-code"

  async def test_an_answer_without_a_refresh_token_is_refused(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "at", "expires_in": 3600}))
    with pytest.raises(RuntimeError, match="No refresh token"):
      await exchange_code_for_tokens(CLIENT, "code")

  async def test_a_refusal_carries_googles_answer(self, wire: Wire) -> None:
    wire.answers(httpx.Response(400, text="Bad Request"))
    with pytest.raises(RuntimeError, match="400 Bad Request"):
      await exchange_code_for_tokens(CLIENT, "code")


@pytest.mark.asyncio
class TestRefresh:
  async def test_gives_a_fresh_access_token(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "new-at", "expires_in": 3600}))
    assert await refresh_access_token(CLIENT, "old-refresh") == "new-at"
    assert wire.form(0)["refresh_token"] == "old-refresh"

  async def test_a_refusal_carries_the_status_and_the_body(self, wire: Wire) -> None:
    wire.answers(httpx.Response(400, text='{"error":"invalid_grant"}'))
    with pytest.raises(GoogleTokenRefreshError, match="400") as refused:
      await refresh_access_token(CLIENT, "dead-refresh")
    assert (refused.value.status, refused.value.body) == (400, '{"error":"invalid_grant"}')


@pytest.mark.parametrize(
  ("status", "body", "dead"),
  [
    (400, '{"error":"invalid_grant"}', True),
    (400, '{"error":"invalid_request"}', False),
    (500, '{"error":"invalid_grant"}', False),
    (503, "Service Unavailable", False),
  ],
)
def test_only_a_400_with_invalid_grant_is_a_dead_token(status: int, body: str, dead: bool) -> None:
  assert GoogleTokenRefreshError(status, body).is_invalid_grant is dead


class TestLacksDriveScope:
  def test_when_the_granted_scopes_leave_drive_out(self) -> None:
    assert lacks_drive_scope(EMAIL_ONLY)

  def test_not_when_drive_was_granted(self) -> None:
    assert not lacks_drive_scope(f"{EMAIL_ONLY} {DRIVE_FILE}")

  @pytest.mark.parametrize("scope", [None, ""])
  def test_not_when_google_states_no_scopes(self, scope: str | None) -> None:
    assert not lacks_drive_scope(scope)


@pytest.mark.asyncio
class TestProviderExchange:
  async def test_refuses_a_grant_with_the_drive_box_unticked_before_anything_else(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": EMAIL_ONLY}))
    with pytest.raises(CloudScopeMissingError, match="granted: openid"):
      await google_drive_provider.exchange_code(ORIGIN, "code")
    # No revoke either: it would end the account's grant for every company connected with it.
    assert len(wire.requests) == 1

  async def test_accepts_a_grant_with_drive(self, wire: Wire) -> None:
    wire.answers(
      answer({"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": f"openid {DRIVE_FILE}"}), answer({"email": "backup@example.com"})
    )
    assert await google_drive_provider.exchange_code(ORIGIN, "code") == CloudGrant("rt", "backup@example.com")
    assert wire.requests[1].headers["Authorization"] == "Bearer at"

  async def test_refreshes_through_the_deployments_client(self, wire: Wire) -> None:
    wire.answers(answer({"access_token": "new-at"}))
    assert await google_drive_provider.refresh_access_token("rt", ORIGIN) == "new-at"
    assert wire.form(0)["client_id"] == "test-client-id"


@pytest.mark.asyncio
class TestRevoke:
  async def test_sends_the_token_in_the_body_never_in_the_url(self, wire: Wire) -> None:
    wire.answers(httpx.Response(200))
    await revoke_token("refresh-secret")
    assert wire.urls() == ["https://oauth2.googleapis.com/revoke"]
    assert wire.requests[0].content == b"token=refresh-secret"

  async def test_never_raises_when_google_does_not_answer(self, wire: Wire) -> None:
    wire.answers(httpx.ConnectError("fetch failed"))
    await revoke_token("t")
    assert len(wire.requests) == 1
