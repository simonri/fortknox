"""Zettle partner-hosted OAuth 2.0, authorization code grant (port of src/extensions/general/zettle/lib/oauth.ts).

Scopes: READ:PURCHASE (Purchase API) + READ:USERINFO (users/self for the organization UUID that becomes store_scope).
Refresh tokens rotate: every refresh returns a new refresh token that MUST replace the previous one."""

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from api.common.fetch_with_timeout import OAUTH_REVOKE_TIMEOUT_MS, OAUTH_TIMEOUT_MS, FetchWithTimeoutOptions, fetch_with_timeout
from api.settings import settings
from api.zettle import credentials

_AUTH_ENDPOINT = "https://oauth.zettle.com/authorize"
_TOKEN_ENDPOINT = "https://oauth.zettle.com/token"
_USERS_SELF_ENDPOINT = "https://oauth.zettle.com/users/self"
_DISCONNECT_ENDPOINT = "https://oauth.zettle.com/application-connections/self"

ZETTLE_OAUTH_SCOPES = "READ:PURCHASE READ:USERINFO"
"""Space-separated scopes requested at authorize time."""

_DEFAULT_EXPIRES_IN = 7200


class ZettleOAuthError(Exception):
  def __init__(self, message: str, status: int) -> None:
    super().__init__(message)
    self.message = message
    self.status = status


@dataclass(frozen=True, slots=True)
class ZettleTokenPair:
  access_token: str
  refresh_token: str
  expires_in: float


@dataclass(frozen=True, slots=True)
class ZettleUserSelf:
  uuid: str
  organization_uuid: str


def get_zettle_client_credentials() -> tuple[str, str]:
  """(client_id, client_secret)."""
  if not settings.ZETTLE_CLIENT_ID or not settings.ZETTLE_CLIENT_SECRET:
    raise RuntimeError("Zettle OAuth is not configured: set ZETTLE_CLIENT_ID and ZETTLE_CLIENT_SECRET")
  return settings.ZETTLE_CLIENT_ID, settings.ZETTLE_CLIENT_SECRET


def get_zettle_redirect_uri() -> str:
  """The registered redirect_uri: the web app's hop page at the path of the API route (oauth_browser_hop)."""
  if not settings.FRONTEND_BASE_URL:
    raise RuntimeError("FRONTEND_BASE_URL is required for Zettle OAuth")
  return f"{settings.FRONTEND_BASE_URL.removesuffix('/')}/extensions/zettle/callback"


def build_authorize_url(state: str) -> str:
  if not credentials.is_zettle_configured():
    raise RuntimeError("Zettle is not configured")
  client_id, _ = get_zettle_client_credentials()
  params = {
    "response_type": "code",
    "scope": ZETTLE_OAUTH_SCOPES,
    "client_id": client_id,
    "redirect_uri": get_zettle_redirect_uri(),
    "state": state,
  }
  return f"{_AUTH_ENDPOINT}?{urlencode(params)}"


def _text(value: Any) -> str | None:
  return value if isinstance(value, str) and value else None


async def _post_token(body: dict[str, str]) -> ZettleTokenPair:
  res = await fetch_with_timeout(
    _TOKEN_ENDPOINT,
    {
      "method": "POST",
      "headers": {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
      "body": urlencode(body),
      # A redirected POST could be replayed cross-origin. Refuse redirects so client_secret never leaves oauth.zettle.com.
      "redirect": "error",
    },
    FetchWithTimeoutOptions(timeout_ms=OAUTH_TIMEOUT_MS, description="Zettle token exchange"),
  )
  await res.aread()
  if not res.is_success:
    raise ZettleOAuthError(f"Zettle token exchange failed: {res.status_code}{f' {res.text}' if res.text else ''}", res.status_code)
  answer = json.loads(res.text)
  access_token, refresh_token = _text(answer.get("access_token")), _text(answer.get("refresh_token"))
  if access_token is None:
    raise ZettleOAuthError("Zettle token exchange returned no access token", 0)
  if refresh_token is None:
    raise ZettleOAuthError("Zettle token exchange returned no refresh token", 0)
  expires_in = answer.get("expires_in")
  valid = isinstance(expires_in, int | float) and not isinstance(expires_in, bool)
  return ZettleTokenPair(access_token=access_token, refresh_token=refresh_token, expires_in=expires_in if valid else _DEFAULT_EXPIRES_IN)


async def exchange_code_for_tokens(code: str) -> ZettleTokenPair:
  client_id, client_secret = get_zettle_client_credentials()
  return await _post_token(
    {
      "grant_type": "authorization_code",
      "code": code,
      "client_id": client_id,
      "client_secret": client_secret,
      "redirect_uri": get_zettle_redirect_uri(),
    }
  )


async def refresh_access_token(refresh_token: str) -> ZettleTokenPair:
  """Exchange a refresh token for a new access + refresh pair. Callers MUST persist the new refresh_token (Zettle rotates
  it on every refresh)."""
  client_id, client_secret = get_zettle_client_credentials()
  return await _post_token({"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id, "client_secret": client_secret})


async def fetch_user_self(access_token: str) -> ZettleUserSelf:
  res = await fetch_with_timeout(
    _USERS_SELF_ENDPOINT,
    {"method": "GET", "headers": {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}},
    FetchWithTimeoutOptions(timeout_ms=OAUTH_TIMEOUT_MS, description="Zettle users/self"),
  )
  await res.aread()
  if not res.is_success:
    raise ZettleOAuthError(f"Zettle users/self failed: {res.status_code}", res.status_code)
  answer = json.loads(res.text)
  organization_uuid = _text(answer.get("organizationUuid"))
  if organization_uuid is None:
    raise ZettleOAuthError("Zettle users/self returned no organizationUuid", 0)
  return ZettleUserSelf(uuid=_text(answer.get("uuid")) or "", organization_uuid=organization_uuid)


async def disconnect_application(access_token: str) -> None:
  """Best-effort remote revoke; the local revoke still proceeds if this fails."""
  try:
    res = await fetch_with_timeout(
      _DISCONNECT_ENDPOINT,
      {"method": "DELETE", "headers": {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}},
      FetchWithTimeoutOptions(timeout_ms=OAUTH_REVOKE_TIMEOUT_MS, description="Zettle disconnect"),
    )
    await res.aclose()
  except Exception:
    return


def is_revoked_oauth_error(error: BaseException) -> bool:
  return isinstance(error, ZettleOAuthError) and error.status in (400, 401, 403)
