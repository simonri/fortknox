"""The logins of the migration providers (port of src/lib/providers/oauth-config.ts and {fortnox,visma,bjornlunden,briox,
wint}/oauth.ts, ported early by import_export.api.04; FortnoxOAuthError is in provider_errors)."""

import base64
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, NotRequired, TypedDict

import httpx

from api.auth.proxy import _form_encode
from api.common.execution_budget import execution_budget_signal
from api.common.fetch_with_timeout import OAUTH_TIMEOUT_MS, FetchWithTimeoutOptions, fetch_with_timeout
from api.common.js_error import js_str, js_trim
from api.common.js_json import js_stringify, js_to_number, json_parse
from api.mailer.community_templates import encode_uri_component
from api.migration_providers.briox_client import BRIOX_BASE_URL, BrioxApiError
from api.migration_providers.provider_errors import FortnoxOAuthError
from api.migration_providers.provider_http import refused_body
from api.migration_providers.wint_client import WINT_BASE_URL, WintApiError
from api.settings import settings


@dataclass(frozen=True, slots=True)
class OAuthConfig:
  client_id: str = ""
  client_secret: str = ""
  redirect_uri: str = ""


class TokenResponse(TypedDict):
  access_token: str
  refresh_token: str
  token_type: NotRequired[str]
  expires_in: float


def get_oauth_config(provider: str) -> OAuthConfig:
  """The app-level credentials of a provider. Briox, Bokio and WINT have none: the user's own are used per consent."""
  if provider == "fortnox":
    return OAuthConfig(settings.FORTNOX_CLIENT_ID, settings.FORTNOX_CLIENT_SECRET, settings.FORTNOX_REDIRECT_URI)
  if provider == "visma":
    return OAuthConfig(settings.VISMA_CLIENT_ID, settings.VISMA_CLIENT_SECRET, settings.VISMA_REDIRECT_URI)
  if provider == "bjornlunden":
    return OAuthConfig(settings.BJORN_LUNDEN_CLIENT_ID, settings.BJORN_LUNDEN_CLIENT_SECRET)
  if provider in ("briox", "bokio", "wint"):
    return OAuthConfig()
  raise ValueError(f"Unknown provider: {provider}")


def _form(params: Mapping[str, str]) -> str:
  """URLSearchParams.toString()."""
  return "&".join(f"{_form_encode(key)}={_form_encode(value)}" for key, value in params.items())


async def _post(url: str, description: str, *, headers: Mapping[str, str], body: str | None = None) -> httpx.Response:
  """A POST to a token endpoint, its body read."""
  response = await fetch_with_timeout(
    url,
    {"method": "POST", "signal": execution_budget_signal(), "headers": headers, "body": body},
    FetchWithTimeoutOptions(timeout_ms=OAUTH_TIMEOUT_MS, description=description),
  )
  if response.is_success:
    await response.aread()
  return response


_FORM_HEADERS: Final = {"Content-Type": "application/x-www-form-urlencoded"}


def _basic_auth(config: OAuthConfig) -> dict[str, str]:
  encoded = base64.b64encode(f"{config.client_id}:{config.client_secret}".encode("latin-1")).decode()
  return {"Authorization": f"Basic {encoded}"}


# ── Fortnox ──────────────────────────────────────────────────────────────────────────────────────────────────────

FORTNOX_AUTH_URL: Final = "https://apps.fortnox.se/oauth-v1/auth"
FORTNOX_TOKEN_URL: Final = "https://apps.fortnox.se/oauth-v1/token"

_FORTNOX_BASE_SCOPES: Final = ("companyinformation", "invoice", "supplierinvoice", "customer", "supplier", "bookkeeping")
FORTNOX_DOCUMENT_SCOPES: Final = ("archive", "connectfile")
"""Arkivplats and Koppla filer: what the voucher attachment import reads."""
FORTNOX_ASSET_SCOPES: Final = ("assets",)
"""The asset register (anläggningsregistret)."""


def fortnox_scope_flag(value: str | None, hosted_default: bool) -> bool:
  """Whether the registered Fortnox app carries a scope: a deployment runs its own app, so each flag is a setting, "true"
  or "false", with the hosted registration's answer when it is empty. Asking for a scope the registration lacks makes
  Fortnox refuse the login with invalid_scope before the user can sign in, so a typo reads as false."""
  trimmed = js_trim(value or "")
  return trimmed == "true" if trimmed else hosted_default


def fortnox_document_scopes_approved() -> bool:
  """Gates the opt-in document consent and the document import's error message, never the ordinary connect: a user is
  never told to reconnect for a permission that is not asked for."""
  return fortnox_scope_flag(settings.FORTNOX_DOCUMENT_SCOPES_APPROVED, True)


def fortnox_asset_scopes_approved() -> bool:
  """When true the ordinary connect asks for the asset register, which needs no customer licence of its own. A consent
  minted without it reports assets as skipped."""
  return fortnox_scope_flag(settings.FORTNOX_ASSET_SCOPES_APPROVED, False)


def fortnox_consent_scopes(*, documents: bool | None = None) -> list[str]:
  """The scopes a Fortnox consent is minted with. The document scopes are asked for per authorize call: Fortnox derives
  the licences a customer must hold from what is requested. The base scopes always ride along, since the callback
  overwrites the consent's tokens in place."""
  return [
    *_FORTNOX_BASE_SCOPES,
    *(FORTNOX_DOCUMENT_SCOPES if documents and fortnox_document_scopes_approved() else ()),
    *(FORTNOX_ASSET_SCOPES if fortnox_asset_scopes_approved() else ()),
  ]


def build_fortnox_auth_url(config: OAuthConfig, *, scopes: Sequence[str] | None = None, state: str | None = None) -> str:
  params = {
    "client_id": config.client_id,
    "redirect_uri": config.redirect_uri,
    "response_type": "code",
    "access_type": "offline",
    "scope": " ".join(scopes or fortnox_consent_scopes()),
  }
  return f"{FORTNOX_AUTH_URL}?{_form(params | ({'state': state} if state else {}))}"


async def exchange_fortnox_code(config: OAuthConfig, code: str) -> TokenResponse:
  body = _form({"grant_type": "authorization_code", "code": code, "redirect_uri": config.redirect_uri})
  response = await _post(FORTNOX_TOKEN_URL, "Fortnox token exchange", headers=_FORM_HEADERS | _basic_auth(config), body=body)
  if not response.is_success:
    await refused_body(response)
    raise FortnoxOAuthError.from_response(response, "exchange")
  return json_parse(response.content)


async def refresh_fortnox_token(config: OAuthConfig, refresh_token: str) -> TokenResponse:
  if not js_trim(config.client_id) or not js_trim(config.client_secret):
    raise FortnoxOAuthError("refresh", 0, "invalid_client")
  body = _form({"grant_type": "refresh_token", "refresh_token": refresh_token})
  response = await _post(FORTNOX_TOKEN_URL, "Fortnox token refresh", headers=_FORM_HEADERS | _basic_auth(config), body=body)
  if not response.is_success:
    await refused_body(response)
    raise FortnoxOAuthError.from_response(response, "refresh")
  return json_parse(response.content)


# ── Visma eAccounting ────────────────────────────────────────────────────────────────────────────────────────────

VISMA_AUTH_URL: Final = "https://identity.vismaonline.com/connect/authorize"
VISMA_TOKEN_URL: Final = "https://identity.vismaonline.com/connect/token"

_VISMA_SCOPES: Final = ("ea:api", "offline_access", "ea:sales", "ea:accounting", "ea:purchase")
_EACCOUNTING_ACR_VALUE: Final = "service:44643EB1-3F76-4C1C-A672-402AE8085934"
_VISMA_PROMPTS: Final = frozenset({"none", "login", "consent", "select_account"})


def build_visma_auth_url(
  config: OAuthConfig, *, scopes: Sequence[str] | None = None, state: str | None = None, acr_values: str | None = None, prompt: str = "select_account"
) -> str:
  params = {
    "client_id": config.client_id,
    "redirect_uri": config.redirect_uri,
    "response_type": "code",
    "prompt": prompt if prompt in _VISMA_PROMPTS else "select_account",
    "acr_values": _EACCOUNTING_ACR_VALUE if acr_values is None else acr_values,
    "scope": " ".join(scopes or _VISMA_SCOPES),
  }
  return f"{VISMA_AUTH_URL}?{_form(params | ({'state': state} if state else {}))}"


async def _visma_token(config: OAuthConfig, grant: Mapping[str, str], operation: str) -> TokenResponse:
  response = await _post(VISMA_TOKEN_URL, f"Visma token {operation}", headers=_FORM_HEADERS | _basic_auth(config), body=_form(grant))
  if not response.is_success:
    raise RuntimeError(f"Visma token {operation} failed: {response.status_code} {await refused_body(response)}")
  return json_parse(response.content)


async def exchange_visma_code(config: OAuthConfig, code: str) -> TokenResponse:
  return await _visma_token(config, {"grant_type": "authorization_code", "code": code, "redirect_uri": config.redirect_uri}, "exchange")


async def refresh_visma_token(config: OAuthConfig, refresh_token: str) -> TokenResponse:
  return await _visma_token(config, {"grant_type": "refresh_token", "refresh_token": refresh_token}, "refresh")


# ── Björn Lundén ─────────────────────────────────────────────────────────────────────────────────────────────────

BL_AUTH_URL: Final = "https://apigateway.blinfo.se/auth/oauth/v2/token"


async def fetch_bjorn_lunden_token(client_id: str, client_secret: str) -> TokenResponse:
  body = _form({"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret})
  response = await _post(BL_AUTH_URL, "Björn Lundén token request", headers=_FORM_HEADERS, body=body)
  if not response.is_success:
    raise RuntimeError(f"Björn Lunden token request failed: {response.status_code} {await refused_body(response)}")
  data = json_parse(response.content)
  token_type, expires_in = data.get("token_type"), data.get("expires_in")
  return {
    "access_token": data.get("access_token"),
    "refresh_token": "",
    "token_type": "Bearer" if token_type is None else token_type,
    "expires_in": 3600 if expires_in is None else expires_in,
  }


async def refresh_bjorn_lunden_token() -> TokenResponse:
  """Our app's own token: BL has no login per customer."""
  config = get_oauth_config("bjornlunden")
  if not config.client_id or not config.client_secret:
    raise RuntimeError("BJORN_LUNDEN_CLIENT_ID and BJORN_LUNDEN_CLIENT_SECRET must be set")
  return await fetch_bjorn_lunden_token(config.client_id, config.client_secret)


# ── Briox ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _briox_token(url: str, description: str) -> TokenResponse:
  response = await _post(url, description, headers={"Content-Type": "application/json"})
  if not response.is_success:
    # The status tells wrong credentials (400, 401, 404 from /token) from a failing upstream.
    body = await refused_body(response)
    raise BrioxApiError(f"{description} failed: {response.status_code} {body}", response.status_code, body)
  data = json_parse(response.content)["data"]
  # Documented as a string; NaN, and so not above 0, for anything unreadable.
  expires_in = js_to_number(js_str(data.get("expire_timestamp"))) - int(time.time())
  return {
    "access_token": data.get("access_token"),
    "refresh_token": data.get("refresh_token"),
    "token_type": "Bearer",
    "expires_in": expires_in if 0 < expires_in < float("inf") else 3600,
  }


async def exchange_briox_code(account_id: str, application_token: str) -> TokenResponse:
  """`account_id` is the user's own Briox account number, not a credential of ours. The application token works once."""
  url = f"{BRIOX_BASE_URL}/token?clientid={encode_uri_component(account_id)}&token={encode_uri_component(application_token)}"
  return await _briox_token(url, "Briox token exchange")


async def refresh_briox_token(refresh_token: str, current_access_token: str) -> TokenResponse:
  """Briox wants the expired access token beside the refresh token, and rotates both."""
  url = f"{BRIOX_BASE_URL}/tokenrefresh?refreshtoken={encode_uri_component(refresh_token)}&token={encode_uri_component(current_access_token)}"
  return await _briox_token(url, "Briox token refresh")


# ── WINT ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_WINT_LOGIN_STATES: Final = (
  "Success",
  "WrongUsernameOrPassword",
  "AccountLocked",
  "NoCompanies",
  "Timeout",
  "UnknownBankIdError",
  "IncorrectPersonalNumber",
  "ForceLoginWithBankId",
)
_WINT_FALLBACK_SECONDS: Final = 15 * 60


class WintLoginRejectedError(Exception):
  def __init__(self, state: str) -> None:
    super().__init__(f"WINT rejected the login: {state}")
    self.state = state


def _wint_login_state(state: Any) -> str:
  """WINT serializes the state as its name or as its ordinal."""
  if isinstance(state, bool) or not isinstance(state, int | float | str) or state == "":
    return "Unknown"
  number = js_to_number(state) if isinstance(state, str) else float(state)
  if number.is_integer() and 0 <= number < len(_WINT_LOGIN_STATES):
    return _WINT_LOGIN_STATES[int(number)]
  return state if isinstance(state, str) else f"Unknown({js_str(state)})"


def jwt_expires_in_seconds(token: str, now_ms: float | None = None) -> int:
  """The lifetime an access token claims in its `exp`, since WINT documents none; 15 minutes for a token that cannot be
  read or has expired, so the refresh engages early rather than never."""
  parts = token.split(".")
  if len(parts) != 3:
    return _WINT_FALLBACK_SECONDS
  try:
    payload = json_parse(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)).decode(errors="replace"))
    exp = payload["exp"]
    seconds = (js_to_number(exp) if isinstance(exp, str) else float(exp)) - (time.time() * 1000 if now_ms is None else now_ms) / 1000
    return int(seconds) if seconds >= 1 else _WINT_FALLBACK_SECONDS
  except Exception:
    return _WINT_FALLBACK_SECONDS


async def _wint_auth(path: str, body: Any, context: str) -> TokenResponse:
  headers = {"Content-Type": "application/json", "Accept": "application/json"}
  response = await _post(f"{WINT_BASE_URL}{path}", context, headers=headers, body=js_stringify(body))
  if not response.is_success:
    raise WintApiError(f"{context} failed: {response.status_code}", response.status_code, await refused_body(response))
  auth = json_parse(response.content)
  # Only an explicit Success: an ambiguous answer accepted here is a consent that looks connected and cannot refresh.
  state = _wint_login_state(auth.get("State"))
  if state != "Success":
    raise WintLoginRejectedError(state)
  tokens = auth.get("AuthTokens") or {}
  access_token, refresh_token = tokens.get("AccessToken"), tokens.get("RefreshToken")
  if not access_token or not refresh_token:
    raise WintApiError(f"{context}: response carried an incomplete token pair", 502)
  return {"access_token": access_token, "refresh_token": refresh_token, "token_type": "Bearer", "expires_in": jwt_expires_in_seconds(access_token)}


async def login_wint(mail: str, password: str) -> TokenResponse:
  """The user's WINT login exchanged once for a token pair. The password is used here and nowhere else: never stored,
  logged or echoed."""
  return await _wint_auth("/api/Auth/jwt", {"Mail": mail, "Password": password}, "WINT login")


async def refresh_wint_token(refresh_token: str) -> TokenResponse:
  """The refresh token goes as a bare JSON string; both tokens are rotated."""
  return await _wint_auth("/api/Auth/refresh", refresh_token, "WINT token refresh")
