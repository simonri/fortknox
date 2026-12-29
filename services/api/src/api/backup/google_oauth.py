"""The Google OAuth client of the cloud backup (port of src/extensions/general/cloud-backup/lib/google-oauth.ts). The
endpoints and the requests are api.auth.google_oauth's, shared with the mail integration; the client, the scope and what a
refusal becomes are ours."""

from typing import NotRequired, TypedDict, cast

from api.auth.google_oauth import GoogleConsentRequest, GoogleOAuthClient, build_google_consent_url, exchange_google_code, refresh_google_access_token
from api.auth.google_revoke import revoke_google_token
from api.backup.cloud_provider import CloudTokenRefreshError
from api.backup.provider_answer import read_json, read_text
from api.common.fetch_with_timeout import OAUTH_TIMEOUT_MS, FetchWithTimeoutOptions, fetch_with_timeout
from api.settings import settings

# Only the files this app made.
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
USERINFO_ENDPOINT = "https://openidconnect.googleapis.com/v1/userinfo"
# Registered with Google as an authorised redirect URI: never change it.
GOOGLE_CALLBACK_PATH = "/oauth/callback"


class GoogleTokens(TypedDict):
  access_token: str
  refresh_token: str
  expires_in: int
  # Space-separated: what Google granted, not what was asked for.
  scope: NotRequired[str]


class GoogleTokenRefreshError(CloudTokenRefreshError):
  """Google's token endpoint refused a refresh."""

  def __init__(self, status: int, body: str) -> None:
    super().__init__("Google", status, body)


def lacks_drive_scope(scope: str | None) -> bool:
  """lacksDriveScope: Google's own answer shows that the grant cannot write to Drive (the consent screen lets a person untick
  the Drive box and still approve). Only a stated scope list without drive.file counts: none stated means "identical to the
  scope requested" (RFC 6749, 5.1), and the sync still catches a grant that lacks it."""
  scopes = [name for name in (scope or "").split(" ") if name]
  return bool(scopes) and DRIVE_SCOPE not in scopes


def is_google_oauth_configured() -> bool:
  return bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET)


def google_oauth_client(origin: str) -> GoogleOAuthClient:
  """getOAuthEnv."""
  if not is_google_oauth_configured():
    raise RuntimeError("Google OAuth is not configured: set FORTKNOX_GOOGLE_CLIENT_ID and FORTKNOX_GOOGLE_CLIENT_SECRET")
  return GoogleOAuthClient(settings.GOOGLE_CLIENT_ID, settings.GOOGLE_CLIENT_SECRET, f"{origin}/extensions/ext/cloud-backup{GOOGLE_CALLBACK_PATH}")


def build_authorization_url(client: GoogleOAuthClient, state: str) -> str:
  return build_google_consent_url(client, GoogleConsentRequest(f"openid email {DRIVE_SCOPE}", state, include_granted_scopes=True))


async def exchange_code_for_tokens(client: GoogleOAuthClient, code: str) -> GoogleTokens:
  response = await exchange_google_code(client, code, FetchWithTimeoutOptions(OAUTH_TIMEOUT_MS, "Google token exchange"))
  if not response.is_success:
    raise RuntimeError(f"Google token exchange failed: {response.status_code} {await read_text(response)}")
  tokens = await read_json(response)
  if not tokens.get("refresh_token"):
    raise RuntimeError("No refresh token returned: Google only issues one on first consent. Revoke the app at myaccount.google.com/permissions and try again.")
  return cast(GoogleTokens, tokens)


async def refresh_access_token(client: GoogleOAuthClient, refresh_token: str) -> str:
  """A fresh access token. Raises GoogleTokenRefreshError."""
  response = await refresh_google_access_token(client, refresh_token, FetchWithTimeoutOptions(OAUTH_TIMEOUT_MS, "Google token refresh"))
  if not response.is_success:
    raise GoogleTokenRefreshError(response.status_code, await read_text(response))
  return (await read_json(response))["access_token"]


async def revoke_token(token: str) -> None:
  """Best effort: it never raises, so a disconnect completes here whatever Google answers."""
  await revoke_google_token(token)


async def fetch_user_email(access_token: str) -> str:
  response = await fetch_with_timeout(
    USERINFO_ENDPOINT, {"headers": {"Authorization": f"Bearer {access_token}"}}, FetchWithTimeoutOptions(OAUTH_TIMEOUT_MS, "Google userinfo fetch")
  )
  if not response.is_success:
    await response.aclose()
    raise RuntimeError(f"Failed to fetch Google user info: {response.status_code}")
  return (await read_json(response)).get("email") or "unknown@google"
