"""Skatteverket's OAuth2 `per` (BankID) flow for this instance (src/extensions/general/skatteverket/lib/oauth.ts): direct on
the instance's own client, or through the connector broker when that is the route. `build_authorize_url` stays
direct-only: a connector-mode authorization starts with start_connector_authorization."""

import time

from api.mcp.service import skatteverket_connector_mode
from api.mcp.skatteverket_oauth import build_skv_authorize_url, exchange_skv_code, generate_pkce_pair, refresh_skv_token, skv_default_scopes
from api.skatteverket.connector_mode import exchange_connector_code, refresh_connector_token
from api.skatteverket.token_store import SkatteverketTokens

__all__ = ["build_authorize_url", "exchange_code_for_tokens", "generate_pkce_pair", "refresh_access_token"]


def build_authorize_url(redirect_uri: str, state: str, *, scope: str | None = None, code_challenge: str | None = None) -> str:
  """Where the user is sent to authenticate with BankID."""
  return build_skv_authorize_url(redirect_uri, state, scope=scope, code_challenge=code_challenge)


def _expires_at(expires_in: float | None) -> int:
  return int(time.time() * 1000 + (3600 if expires_in is None else expires_in) * 1000)


async def exchange_code_for_tokens(code: str, redirect_uri: str, code_verifier: str | None = None, connector_state: str | None = None) -> SkatteverketTokens:
  """Exchange an authorization code, at once: it expires in five minutes."""
  connector = skatteverket_connector_mode()
  if connector:
    if not connector_state:
      # Started before connector mode was on (or a state row without its connector_state): the broker cannot exchange it.
      raise RuntimeError("connector_state saknas: anslutningsflödet startades inte via connectorn. Starta om anslutningen.")
    data = await exchange_connector_code(connector, code=code, redirect_uri=redirect_uri, code_verifier=code_verifier, connector_state=connector_state)
    scope = data.get("scope")
    return SkatteverketTokens(
      data["access_token"], data.get("refresh_token"), _expires_at(data.get("expires_in")), 0, skv_default_scopes() if scope is None else scope
    )
  direct = await exchange_skv_code(code, redirect_uri, code_verifier)
  return SkatteverketTokens(direct["access_token"], direct["refresh_token"], _expires_at(direct["expires_in"]), 0, direct["scope"])


async def refresh_access_token(refresh_token: str, previous_refresh_count: int) -> SkatteverketTokens:
  """Refresh with a stored refresh token (at most 10 per consent). Each refresh answers a new refresh token that must be
  stored. The broker's terminal dialects are classified by the API client; its generic 502 stays a raw error."""
  connector = skatteverket_connector_mode()
  if connector:
    data = await refresh_connector_token(connector, refresh_token)
    return SkatteverketTokens(
      data["access_token"], data.get("refresh_token"), _expires_at(data.get("expires_in")), previous_refresh_count + 1, data.get("scope") or ""
    )
  direct = await refresh_skv_token(refresh_token)
  return SkatteverketTokens(direct["access_token"], direct["refresh_token"], _expires_at(direct["expires_in"]), previous_refresh_count + 1, direct["scope"])
