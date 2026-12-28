"""The Dropbox OAuth 2.0 client (port of src/extensions/general/cloud-backup/lib/dropbox-oauth.ts). The app's access type is
"App folder": Dropbox keeps it inside Apps/<app name>/, every path is relative to that, and it never sees the rest."""

import contextlib
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from api.backup.cloud_provider import CloudTokenRefreshError
from api.backup.provider_answer import read_json, read_text
from api.common.fetch_with_timeout import OAUTH_REVOKE_TIMEOUT_MS, OAUTH_TIMEOUT_MS, FetchWithTimeoutOptions, fetch_with_timeout
from api.settings import settings

AUTH_ENDPOINT = "https://www.dropbox.com/oauth2/authorize"
TOKEN_ENDPOINT = "https://api.dropboxapi.com/oauth2/token"
REVOKE_ENDPOINT = "https://api.dropboxapi.com/2/auth/token/revoke"
ACCOUNT_ENDPOINT = "https://api.dropboxapi.com/2/users/get_current_account"
# Writing and reading the app's own folder, and the account's name for the page.
SCOPES = ("files.content.write", "files.content.read", "account_info.read")
DROPBOX_CALLBACK_PATH = "/oauth/dropbox/callback"


@dataclass(frozen=True, slots=True)
class DropboxOAuthClient:
  app_key: str
  app_secret: str
  redirect_uri: str


class DropboxTokenRefreshError(CloudTokenRefreshError):
  """Dropbox's token endpoint refused a refresh: 400 invalid_grant once the person has disconnected the app."""

  def __init__(self, status: int, body: str) -> None:
    super().__init__("Dropbox", status, body)


def is_dropbox_oauth_configured() -> bool:
  return bool(settings.DROPBOX_APP_KEY and settings.DROPBOX_APP_SECRET)


def dropbox_oauth_client(origin: str) -> DropboxOAuthClient:
  """getDropboxOAuthEnv."""
  if not is_dropbox_oauth_configured():
    raise RuntimeError("Dropbox OAuth is not configured: set FORTKNOX_DROPBOX_APP_KEY and FORTKNOX_DROPBOX_APP_SECRET")
  return DropboxOAuthClient(settings.DROPBOX_APP_KEY, settings.DROPBOX_APP_SECRET, f"{origin}/extensions/ext/cloud-backup{DROPBOX_CALLBACK_PATH}")


def build_dropbox_authorization_url(client: DropboxOAuthClient, state: str) -> str:
  params = {
    "client_id": client.app_key,
    "redirect_uri": client.redirect_uri,
    "response_type": "code",
    # Without it there is no refresh token, and the nightly backup dies within hours.
    "token_access_type": "offline",
    "scope": " ".join(SCOPES),
    # A reconnect gets a new refresh token too, as Google's prompt=consent.
    "force_reapprove": "true",
    "state": state,
  }
  return f"{AUTH_ENDPOINT}?{urlencode(params)}"


async def _post_to_token_endpoint(form: dict[str, str], description: str) -> Any:
  return await fetch_with_timeout(
    TOKEN_ENDPOINT,
    {"method": "POST", "headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": urlencode(form)},
    FetchWithTimeoutOptions(OAUTH_TIMEOUT_MS, description),
  )


async def exchange_dropbox_code_for_tokens(client: DropboxOAuthClient, code: str) -> dict[str, Any]:
  """The token answer: access_token, refresh_token, expires_in, account_id."""
  form = {
    "code": code,
    "grant_type": "authorization_code",
    "client_id": client.app_key,
    "client_secret": client.app_secret,
    "redirect_uri": client.redirect_uri,
  }
  response = await _post_to_token_endpoint(form, "Dropbox token exchange")
  if not response.is_success:
    raise RuntimeError(f"Dropbox token exchange failed: {response.status_code} {await read_text(response)}")
  tokens = await read_json(response)
  if not tokens.get("refresh_token"):
    raise RuntimeError("No refresh token returned: the authorization request must use token_access_type=offline.")
  return tokens


async def refresh_dropbox_access_token(client: DropboxOAuthClient, refresh_token: str) -> str:
  """A fresh access token. Raises DropboxTokenRefreshError."""
  form = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client.app_key, "client_secret": client.app_secret}
  response = await _post_to_token_endpoint(form, "Dropbox token refresh")
  if not response.is_success:
    raise DropboxTokenRefreshError(response.status_code, await read_text(response))
  return (await read_json(response))["access_token"]


async def revoke_dropbox_token(access_token: str) -> None:
  """Revoke the grant, by access token: Dropbox has no revoke by refresh token. Best effort: it never raises."""
  with contextlib.suppress(Exception):
    response = await fetch_with_timeout(
      REVOKE_ENDPOINT,
      {"method": "POST", "headers": {"Authorization": f"Bearer {access_token}"}},
      FetchWithTimeoutOptions(OAUTH_REVOKE_TIMEOUT_MS, "Dropbox token revoke"),
    )
    await response.aclose()


async def fetch_dropbox_account_email(access_token: str) -> str:
  # A call without arguments: Dropbox refuses one that has a body or a Content-Type.
  response = await fetch_with_timeout(
    ACCOUNT_ENDPOINT,
    {"method": "POST", "headers": {"Authorization": f"Bearer {access_token}"}},
    FetchWithTimeoutOptions(OAUTH_TIMEOUT_MS, "Dropbox account fetch"),
  )
  if not response.is_success:
    await response.aclose()
    raise RuntimeError(f"Failed to fetch Dropbox account info: {response.status_code}")
  return (await read_json(response)).get("email") or "unknown@dropbox"
