"""Gmail OAuth, read-only (port of src/extensions/general/mail/lib/google-oauth.ts).

The scope is `gmail.readonly` and nothing else. That is enough to search and to download attachment bytes, and it
structurally cannot send, modify or delete: the promise made in the consent screen is enforced by the grant, not by our code
being careful.

Exactly one scope, on purpose. Google's restricted-scope review compares the scopes the authorization URL requests with the
ones declared in the Cloud Console, string for string, and bounced the first submission because the URL also carried `openid
email`. Those only served to learn the mailbox address, which Gmail's profile endpoint returns under gmail.readonly anyway
(api.mail.gmail_client.get_mailbox_address). Adding a scope here means adding it in the console and re-recording the demo
video.

The endpoints and the requests are api.auth.google_oauth's, shared with the cloud backup; revoking a grant is
api.auth.google_revoke.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx

from api.auth.google_oauth import GoogleConsentRequest, GoogleOAuthClient, build_google_consent_url, exchange_google_code, refresh_google_access_token
from api.common.fetch_with_timeout import FetchWithTimeoutOptions
from api.settings import settings

GMAIL_READONLY_SCOPE: Final = "https://www.googleapis.com/auth/gmail.readonly"

# A refresh happens inside every mailbox search, and searches run together, so a stalled token endpoint would hold the whole
# company's hunt open. On timeout the connection simply yields nothing this run.
TOKEN_TIMEOUT_MS: Final = 15_000

# Registered with Google as an authorised redirect URI (the web app's page of this path): never change it.
CALLBACK_PATH: Final = "/extensions/ext/mail/oauth/callback"


def lacks_gmail_scope(scopes: Sequence[str] | None) -> bool:
  """Whether Google's own answer shows that a grant cannot read Gmail: its consent screen lets a person untick a scope and
  still approve. Only a stated list that leaves gmail.readonly out counts. An empty list means Google did not state the
  scopes, which RFC 6749 (5.1) defines as "identical to the scope requested"; a grant that truly lacks the scope still shows
  up as a failed search."""
  return bool(scopes) and GMAIL_READONLY_SCOPE not in (scopes or ())


def is_google_mail_configured() -> bool:
  """Deliberately distinct from the cloud backup's GOOGLE_CLIENT_ID: a different OAuth client in a different project, so one
  integration's credential rotation cannot break the other."""
  return bool(settings.GOOGLE_MAIL_CLIENT_ID and settings.GOOGLE_MAIL_CLIENT_SECRET)


def google_mail_client(origin: str) -> GoogleOAuthClient:
  """getGoogleOAuthEnv."""
  if not is_google_mail_configured():
    raise RuntimeError("Gmail is not configured: set FORTKNOX_GOOGLE_MAIL_CLIENT_ID and FORTKNOX_GOOGLE_MAIL_CLIENT_SECRET")
  return GoogleOAuthClient(settings.GOOGLE_MAIL_CLIENT_ID, settings.GOOGLE_MAIL_CLIENT_SECRET, f"{origin}{CALLBACK_PATH}")


def build_authorization_url(client: GoogleOAuthClient, state: str, code_challenge: str | None = None) -> str:
  """No include_granted_scopes: it lets Google add scopes this app was granted elsewhere to the token it returns here, so a
  mailbox grant could quietly carry more authority than the consent screen showed."""
  return build_google_consent_url(client, GoogleConsentRequest(GMAIL_READONLY_SCOPE, state, code_challenge=code_challenge))


@dataclass(frozen=True, slots=True)
class GoogleTokens:
  access_token: str
  refresh_token: str | None
  expires_at: datetime
  scopes: list[str]


@dataclass(frozen=True, slots=True)
class RefreshedAccessToken:
  access_token: str
  expires_at: datetime


class MailTokenRefreshError(Exception):
  """`permanent` when the grant is dead rather than the request being unlucky."""

  def __init__(self, message: str, permanent: bool) -> None:
    super().__init__(message)
    self.permanent = permanent


async def _body(response: httpx.Response) -> dict[str, Any]:
  await response.aread()
  return response.json()


def _expires_at(body: dict[str, Any]) -> datetime:
  seconds = body.get("expires_in")
  return datetime.now(UTC) + timedelta(seconds=3600 if seconds is None else seconds)


async def exchange_code_for_tokens(client: GoogleOAuthClient, code: str, code_verifier: str | None = None) -> GoogleTokens:
  """`code_verifier` is the PKCE verifier from the state; None for a flow started without one.

  A missing refresh token is None rather than an error, so the callback can check the granted scopes first and then say which
  of the two went wrong. Google withholds one when the account already holds a grant for this client; the fix is removing the
  old access at myaccount.google.com/permissions and connecting again."""
  response = await exchange_google_code(client, code, FetchWithTimeoutOptions(TOKEN_TIMEOUT_MS, "Gmail token exchange"), code_verifier)
  body = await _body(response)
  if not response.is_success or not body.get("access_token"):
    raise RuntimeError(body.get("error_description") or body.get("error") or "Token exchange failed")
  return GoogleTokens(
    access_token=body["access_token"],
    refresh_token=body.get("refresh_token"),
    expires_at=_expires_at(body),
    scopes=[scope for scope in (body.get("scope") or "").split(" ") if scope],
  )


async def refresh_access_token(client: GoogleOAuthClient, refresh_token: str) -> RefreshedAccessToken:
  """Raises MailTokenRefreshError. invalid_grant means revoked, expired or password changed: retrying every night would only
  burn quota, so it is permanent and the connection is parked as needs_reconsent."""
  response = await refresh_google_access_token(client, refresh_token, FetchWithTimeoutOptions(TOKEN_TIMEOUT_MS, "Gmail token refresh"))
  body = await _body(response)
  if not response.is_success or not body.get("access_token"):
    raise MailTokenRefreshError(body.get("error_description") or body.get("error") or "Token refresh failed", body.get("error") == "invalid_grant")
  return RefreshedAccessToken(body["access_token"], _expires_at(body))
