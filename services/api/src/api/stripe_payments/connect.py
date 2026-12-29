"""Stripe Connect (OAuth for Standard accounts) helpers (port of src/extensions/general/stripe/lib/connect.ts).

Fortknox's own Stripe account is the Connect PLATFORM. A company's Stripe account attaches via the OAuth flow; from then
on every API call runs with the platform secret key plus the `Stripe-Account` header. We never hold a per-company key or
token: the stored acct_... id is useless without the platform key, and either side can revoke the connection at any time.

The platform client is billing's (get_stripe), in the Python SDK's shape, synchronous: the calls here run in a thread.
"""

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import anyio

from api.billing import service as billing
from api.settings import settings

_OAUTH_AUTHORIZE_URL = "https://connect.stripe.com/oauth/authorize"
# The OAuth layer reports a severed connection with this phrasing.
_SEVERED = re.compile(r"not connected to your platform|application access may have been revoked", re.IGNORECASE)
_NO_CLIENT_ID = "STRIPE_CONNECT_CLIENT_ID is not configured"


def is_stripe_connect_configured() -> bool:
  """Whether the Connect integration is configured on this deployment."""
  return bool(settings.STRIPE_SECRET_KEY and settings.STRIPE_CONNECT_CLIENT_ID)


def is_live_mode() -> bool:
  """Whether the platform key runs in live mode (payments affect real money)."""
  return settings.STRIPE_SECRET_KEY.startswith("sk_live_")


def connected_account_options(stripe_account_id: str) -> dict[str, str]:
  """Per-request options routing an API call to the connected account."""
  return {"stripe_account": stripe_account_id}


def callback_url() -> str:
  """The redirect_uri: the web app's hop page at the path of the API route (oauth_browser_hop)."""
  return f"{settings.FRONTEND_BASE_URL}/extensions/stripe/callback"


def build_authorize_url(state: str) -> str:
  """The connect.stripe.com authorize URL for the OAuth round trip."""
  if not settings.STRIPE_CONNECT_CLIENT_ID:
    raise RuntimeError(_NO_CLIENT_ID)
  params = {
    "response_type": "code",
    "client_id": settings.STRIPE_CONNECT_CLIENT_ID,
    "scope": "read_write",
    "state": state,
    "redirect_uri": callback_url(),
  }
  return f"{_OAUTH_AUTHORIZE_URL}?{urlencode(params)}"


@dataclass(frozen=True, slots=True)
class ConnectedAccount:
  stripe_account_id: str
  livemode: bool


async def exchange_code_for_account(code: str) -> ConnectedAccount:
  """Exchange the OAuth authorization code for the connected account id."""
  stripe = billing.get_stripe()
  token = await anyio.to_thread.run_sync(lambda: stripe.oauth.token({"grant_type": "authorization_code", "code": code}))
  account_id = getattr(token, "stripe_user_id", None)
  if not account_id:
    raise RuntimeError("Stripe OAuth token response missing stripe_user_id")
  livemode = getattr(token, "livemode", None)
  return ConnectedAccount(stripe_account_id=account_id, livemode=is_live_mode() if livemode is None else livemode)


async def deauthorize_account(stripe_account_id: str) -> None:
  """Revoke the platform's access to a connected account. Idempotent from our side: an already-deauthorized account
  raises, which callers treat as done."""
  if not settings.STRIPE_CONNECT_CLIENT_ID:
    raise RuntimeError(_NO_CLIENT_ID)
  stripe = billing.get_stripe()
  params = {"client_id": settings.STRIPE_CONNECT_CLIENT_ID, "stripe_user_id": stripe_account_id}
  await anyio.to_thread.run_sync(lambda: stripe.oauth.deauthorize(params))


def _dig(value: Any, *names: str) -> Any:
  for name in names:
    value = getattr(value, name, None)
  return value


async def fetch_account_display_name(stripe_account_id: str) -> str | None:
  """Best-effort display name for the settings panel; never raises."""
  try:
    stripe = billing.get_stripe()
    account = await anyio.to_thread.run_sync(lambda: stripe.accounts.retrieve(stripe_account_id))
  except Exception:
    return None
  return _dig(account, "business_profile", "name") or _dig(account, "settings", "dashboard", "display_name") or _dig(account, "email") or None


def is_revoked_connection_error(error: BaseException) -> bool:
  """Whether an API error means the connection itself is dead (the account deauthorized the platform, or no longer
  exists), as opposed to a transient failure. Used to flip a connection to status 'revoked' so the UI offers a reconnect
  instead of retrying forever. Node's `type` 'StripePermissionError' is the Python SDK's stripe.PermissionError."""
  if type(error).__name__ == "PermissionError" and type(error).__module__.split(".")[0] == "stripe":
    return True
  if getattr(error, "code", None) == "account_invalid":
    return True
  return _SEVERED.search(str(error)) is not None
