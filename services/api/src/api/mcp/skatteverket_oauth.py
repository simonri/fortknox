"""Skatteverket OAuth2 (`per`, BankID) helpers (src/lib/connect/upstreams/skatteverket-oauth.ts), ported ahead at the mcp
module's path by skatteverket.api.01: Accounted keeps them in the connect library, which its broker shares.

The scope names were learned the hard way; do not "clean them up": `ska` is the skattekonto REST API (403 "The required
scopes are not authorized" without it), `skahmst` the bulk service, `skattekonto` no real scope (silently dropped). AGI
needs two: `agd` for inlämning and `agdredovisningperiod` (no genitive s) for hantera redovisningsperiod; without the
second a filing signs and then fails on the kvittens."""

import base64
import hashlib
import re
import secrets
from typing import TypedDict
from urllib.parse import urlencode

from api.common.fetch_with_timeout import OAUTH_TIMEOUT_MS, SKATTEVERKET_EXCHANGE_TIMEOUT_MS, FetchWithTimeoutOptions, fetch_with_timeout
from api.common.js_json import json_parse
from api.common.require_https import require_https_url
from api.settings import settings

DEFAULT_OAUTH_BASE_URL = "https://peroauth2.test.skatteverket.se/oauth2/v1/per"
DEFAULT_SCOPES = "momsdeklaration inkforetag skahmst skattekonto ska agd agdredovisningperiod"


class SkvTokenResponse(TypedDict):
  access_token: str
  refresh_token: str | None
  expires_in: int
  scope: str


def skv_oauth_base_url() -> str:
  return require_https_url(settings.SKATTEVERKET_OAUTH_BASE_URL or DEFAULT_OAUTH_BASE_URL, "SKATTEVERKET_OAUTH_BASE_URL")


def skv_default_scopes() -> str:
  return DEFAULT_SCOPES


def _client_id() -> str:
  if not settings.SKATTEVERKET_OAUTH2_CLIENT_ID:
    raise RuntimeError("SKATTEVERKET_OAUTH2_CLIENT_ID is required")
  return settings.SKATTEVERKET_OAUTH2_CLIENT_ID


def _client_secret() -> str:
  if not settings.SKATTEVERKET_OAUTH2_CLIENT_SECRET:
    raise RuntimeError("SKATTEVERKET_OAUTH2_CLIENT_SECRET is required")
  return settings.SKATTEVERKET_OAUTH2_CLIENT_SECRET


def build_skv_authorize_url(redirect_uri: str, state: str, *, scope: str | None = None, code_challenge: str | None = None) -> str:
  params = {
    "client_id": _client_id(),
    "response_type": "code",
    "state": state,
    "redirect_uri": redirect_uri,
    "scope": scope or DEFAULT_SCOPES,
  }
  if code_challenge:
    params |= {"code_challenge": code_challenge, "code_challenge_method": "S256"}
  return f"{skv_oauth_base_url()}/authorize?{urlencode(params)}"


async def exchange_skv_code(code: str, redirect_uri: str, code_verifier: str | None = None) -> SkvTokenResponse:
  body = {
    "grant_type": "authorization_code",
    "client_id": _client_id(),
    "client_secret": _client_secret(),
    "redirect_uri": redirect_uri,
    "code": code,
  }
  if code_verifier:
    body["code_verifier"] = code_verifier
  return await _post_token(body, SKATTEVERKET_EXCHANGE_TIMEOUT_MS, "Skatteverket token exchange")


def is_skv_dead_refresh_token_error(message: str) -> bool:
  """Skatteverket's terminal dead-refresh-token dialects, matched against the message _post_token raises (status and body):
  404 id_not_found or "refresh token is not found", 400 "Refresh Token status is expired" and OAuth2's 400 invalid_grant.
  Config-shaped 400s (invalid_client, invalid_scope) do not match: a reconnect cannot fix those."""
  return bool(
    (re.search(r"\b404\b", message, re.ASCII) and re.search(r"id_not_found|refresh token is not found", message, re.IGNORECASE))
    or (
      re.search(r"\b400\b", message, re.ASCII)
      and (re.search(r"refresh token status is expired", message, re.IGNORECASE) or re.search(r'"error"\s*:\s*"invalid_grant"', message, re.IGNORECASE))
    )
  )


async def refresh_skv_token(refresh_token: str) -> SkvTokenResponse:
  body = {"grant_type": "refresh_token", "client_id": _client_id(), "client_secret": _client_secret(), "refresh_token": refresh_token}
  return await _post_token(body, OAUTH_TIMEOUT_MS, "Skatteverket token refresh")


async def _post_token(body: dict[str, str], timeout_ms: int, description: str) -> SkvTokenResponse:
  response = await fetch_with_timeout(
    f"{skv_oauth_base_url()}/token",
    # redirect 'error': a 307/308 would resend the client secret and the code or refresh token to the redirect target.
    {
      "method": "POST",
      "headers": {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
      "body": urlencode(body),
      "redirect": "error",
    },
    FetchWithTimeoutOptions(timeout_ms=timeout_ms, description=description),
  )
  await response.aread()
  if not response.is_success:
    raise RuntimeError(f"{description} failed ({response.status_code}): {response.text}")
  data = json_parse(response.text)
  expires_in, scope = data.get("expires_in"), data.get("scope")
  return {
    "access_token": data.get("access_token"),
    "refresh_token": data.get("refresh_token"),
    "expires_in": 3600 if expires_in is None else expires_in,
    "scope": DEFAULT_SCOPES if scope is None else scope,
  }


def generate_pkce_pair() -> dict[str, str]:
  def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")

  verifier = b64(secrets.token_bytes(64))
  return {"verifier": verifier, "challenge": b64(hashlib.sha256(verifier.encode()).digest())}
