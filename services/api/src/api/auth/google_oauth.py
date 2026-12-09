"""Google OAuth 2.0 for every integration that holds a Google grant (mail, cloud backup): the consent URL and the token
endpoint (port of src/lib/auth/google-oauth.ts).

Each integration keeps what is its own: the OAuth client (mail and cloud backup are different Google projects), the
scope Google reviewed, and how a refused answer is reported. What lives here is what was copied: the two endpoints, an
offline grant with explicit consent, a form-encoded body (codes and tokens never go in a URL, where proxies and
request logs keep them), and a deadline on every token request.

The token calls return Google's response untouched, so each caller reads the answer exactly as before. Revoking a
grant is api.auth.google_revoke.
"""

from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from api.common.fetch_with_timeout import FetchWithTimeoutOptions, fetch_with_timeout

AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"


@dataclass(frozen=True, slots=True)
class GoogleOAuthClient:
  client_id: str
  client_secret: str
  redirect_uri: str


@dataclass(frozen=True, slots=True)
class GoogleConsentRequest:
  # Space-separated, exactly as declared in the Google Cloud Console.
  scope: str
  # Signed, self-expiring CSRF token the callback checks.
  state: str
  # PKCE S256 challenge (RFC 7636); the verifier rides in the state.
  code_challenge: str | None = None
  # Lets Google add scopes this client was granted elsewhere to the token. Mail leaves it off: a mailbox grant must
  # not carry more authority than its consent screen showed.
  include_granted_scopes: bool = False


def build_google_consent_url(client: GoogleOAuthClient, request: GoogleConsentRequest) -> str:
  """The consent URL. Always an offline grant with explicit consent: that is what returns a refresh token at all, so
  a grant does not die in an hour."""
  params = {
    "client_id": client.client_id,
    "redirect_uri": client.redirect_uri,
    "response_type": "code",
    "scope": request.scope,
    "access_type": "offline",
    "prompt": "consent",
    "state": request.state,
  }
  if request.include_granted_scopes:
    params["include_granted_scopes"] = "true"
  if request.code_challenge:
    params["code_challenge"] = request.code_challenge
    params["code_challenge_method"] = "S256"
  return f"{AUTH_ENDPOINT}?{urlencode(params)}"


async def _post_to_token_endpoint(form: dict[str, str], options: FetchWithTimeoutOptions) -> httpx.Response:
  return await fetch_with_timeout(
    TOKEN_ENDPOINT,
    {"method": "POST", "headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": urlencode(form)},
    options,
  )


async def exchange_google_code(client: GoogleOAuthClient, code: str, options: FetchWithTimeoutOptions, code_verifier: str | None = None) -> httpx.Response:
  """Redeem an authorization code. `code_verifier` is the PKCE verifier, when the flow has one."""
  form = {
    "code": code,
    "client_id": client.client_id,
    "client_secret": client.client_secret,
    "redirect_uri": client.redirect_uri,
    "grant_type": "authorization_code",
  }
  if code_verifier:
    form["code_verifier"] = code_verifier
  return await _post_to_token_endpoint(form, options)


async def refresh_google_access_token(client: GoogleOAuthClient, refresh_token: str, options: FetchWithTimeoutOptions) -> httpx.Response:
  """Trade a refresh token for a fresh access token."""
  return await _post_to_token_endpoint(
    {"refresh_token": refresh_token, "client_id": client.client_id, "client_secret": client.client_secret, "grant_type": "refresh_token"},
    options,
  )
