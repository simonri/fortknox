"""Minimal Zettle Purchase API client for the paid-purchase feed (port of src/extensions/general/zettle/lib/api-client.ts).

The host is fixed (purchase.izettle.com), not tenant input, so SSRF guarding via safe_fetch is unnecessary; fetch_with_timeout covers
hung connections. Auth is a short-lived Bearer access token obtained by refreshing the stored refresh token at the start of each
run."""

from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from api.common import utils
from api.common.fetch_with_timeout import FetchWithTimeoutOptions, fetch_with_timeout
from api.common.js_error import error_message
from api.common.js_json import json_parse
from api.zettle.types import ZettlePurchase

_PURCHASE_BASE = "https://purchase.izettle.com"
ZETTLE_PAGE_SIZE = 100
_REQUEST_TIMEOUT_MS = 30_000
_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
_RETRY_DELAYS_MS = (1_000, 3_000)


class ZettleApiError(Exception):
  """`status` is the HTTP status, or 0 for network-level failures."""

  def __init__(self, message: str, status: int, code: str | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.status = status
    self.code = code


def is_revoked_credentials_error(error: object) -> bool:
  """Whether an API error means the credentials themselves are dead."""
  return isinstance(error, ZettleApiError) and error.status in (401, 403)


@dataclass(frozen=True, slots=True)
class PurchasesPage:
  purchases: list[ZettlePurchase]
  last_purchase_hash: str | None
  has_more: bool


async def _get(url: str, access_token: str) -> httpx.Response:
  return await fetch_with_timeout(
    url,
    {"method": "GET", "headers": {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}},
    FetchWithTimeoutOptions(timeout_ms=_REQUEST_TIMEOUT_MS, description="Zettle Purchase API"),
  )


async def _get_with_retries(url: str, access_token: str) -> httpx.Response:
  """The 2xx answer. Network failures and 429/5xx get a short backoff before the error is surfaced."""
  for delay_ms in (*_RETRY_DELAYS_MS, None):
    try:
      response = await _get(url, access_token)
    except Exception as error:
      if delay_ms is None:
        raise ZettleApiError(f"Zettle request failed: {error_message(error)}", 0) from error
    else:
      if response.is_success:
        return response
      await response.aclose()
      if delay_ms is None or response.status_code not in _RETRYABLE_STATUS:
        raise ZettleApiError(f"Zettle API {response.status_code}", response.status_code)
    await utils.sleep(delay_ms)
  raise AssertionError("unreachable: the last attempt answers or raises")


async def list_purchases_page(access_token: str, *, start_date: str, last_purchase_hash: str | None) -> PurchasesPage:
  """One page of purchases on/after `start_date` (inclusive UTC ISO date or datetime), oldest first so the caller's cursor advances
  chronologically. `last_purchase_hash` is the previous page's, None for page one."""
  params = {"startDate": start_date, "limit": str(ZETTLE_PAGE_SIZE), "descending": "false"}
  if last_purchase_hash:
    params["lastPurchaseHash"] = last_purchase_hash
  response = await _get_with_retries(f"{_PURCHASE_BASE}/purchases/v2?{urlencode(params)}", access_token)

  # An empty page is how the caller learns the window is exhausted (it then moves the cursor to the run start), so a body that cannot
  # be read as a page must fail the run, never pass for an empty one (accounted#115).
  try:
    body = json_parse(await response.aread())
  except Exception:
    body = None
  purchases = body.get("purchases") if isinstance(body, dict) else None
  if not isinstance(purchases, list):
    raise ZettleApiError("Zettle API returned an unreadable purchases page", response.status_code, "invalid_body")
  answered_hash = body["lastPurchaseHash"] if isinstance(body.get("lastPurchaseHash"), str) else None
  next_hash = answered_hash or None
  # Another page exists when this page was full and a hash was returned.
  return PurchasesPage(purchases=purchases, last_purchase_hash=next_hash, has_more=len(purchases) >= ZETTLE_PAGE_SIZE and next_hash is not None)
