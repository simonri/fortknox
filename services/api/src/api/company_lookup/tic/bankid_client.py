"""TIC Identity API client for BankID (port of src/extensions/general/tic/lib/bankid-client.ts).

Direct calls to https://id.tic.io/api/v1/ with the X-Api-Key header: another API surface than the company lookup proxy
(FORTKNOX_TIC_API_PROXY_URL)."""

import json
from typing import Any, Literal, cast

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.fetch import FetchInit
from api.common.fetch_with_timeout import is_timeout_error
from api.common.js_error import error_message
from api.company_lookup.tic.bankid_types import (
  BankIdCollectResponse,
  BankIdPollResponse,
  BankIdSignRequest,
  BankIdStartRequest,
  BankIdStartResponse,
  EnrichmentData,
  EnrichmentRequest,
  EnrichmentResponse,
  EnrichmentType,
)
from api.company_lookup.tic.tic_types import TICAPIError
from api.settings import settings

API_TIMEOUT_MS = 15_000
DEFAULT_IDENTITY_API_URL = "https://id.tic.io/api/v1"


def _config() -> tuple[str, str]:
  if not settings.TIC_IDENTITY_API_KEY:
    raise TICAPIError("FORTKNOX_TIC_IDENTITY_API_KEY is not configured", None, "NOT_CONFIGURED")
  return settings.TIC_IDENTITY_API_URL or DEFAULT_IDENTITY_API_URL, settings.TIC_IDENTITY_API_KEY


async def _identity_fetch(method: Literal["GET", "POST", "DELETE"], path: str, body: Any = None) -> Any:
  base_url, api_key = _config()
  headers = {"X-Api-Key": api_key, "Accept": "application/json"}
  init: FetchInit = {"method": method, "headers": headers, "signal": AbortSignal.timeout(API_TIMEOUT_MS)}
  if body:
    headers["Content-Type"] = "application/json"
    init["body"] = json.dumps(body, ensure_ascii=False)

  try:
    response = await fetch_module.fetch(f"{base_url}{path}", init)
    if response.status_code == 429:
      raise TICAPIError("Rate limit exceeded", 429, "RATE_LIMIT_EXCEEDED")
    if response.status_code == 410:
      # The session failed or expired: the error body is the answer.
      return json.loads(await response.aread())
    if not response.is_success:
      try:
        error_body = (await response.aread()).decode(errors="replace")
      except Exception:
        error_body = response.reason_phrase
      raise TICAPIError(f"TIC Identity API error: {error_body}", response.status_code)
    if response.status_code == 204 or method == "DELETE":
      await response.aclose()
      return None
    return json.loads(await response.aread())
  except TICAPIError:
    raise
  except Exception as error:
    if is_timeout_error(error):
      raise TICAPIError("Request timeout", None, "TIMEOUT") from error
    raise TICAPIError(f"TIC Identity API request failed: {error_message(error)}") from error


async def start_bankid_auth(end_user_ip: str, user_agent: str | None = None) -> BankIdStartResponse:
  """Start a new BankID authentication session."""
  body: BankIdStartRequest = {"endUserIp": end_user_ip}
  if user_agent:
    body["userAgent"] = user_agent
  return cast(BankIdStartResponse, await _identity_fetch("POST", "/auth/bankid/start", body))


async def start_bankid_sign(request: BankIdSignRequest) -> BankIdStartResponse:
  """Start a BankID sign session. It answers the same session shape as an auth start and is driven by the same poll, collect and cancel
  calls; the collect of a completed sign session carries `signature`."""
  return cast(BankIdStartResponse, await _identity_fetch("POST", "/auth/bankid/sign", request))


async def poll_bankid_session(session_id: str) -> BankIdPollResponse:
  """Poll a BankID session for status updates. Call every 2 seconds."""
  return cast(BankIdPollResponse, await _identity_fetch("POST", f"/auth/{session_id}/poll"))


async def collect_bankid_result(session_id: str) -> BankIdCollectResponse:
  """Fetch cached session data (after a webhook or callback, not for polling)."""
  return cast(BankIdCollectResponse, await _identity_fetch("GET", f"/auth/{session_id}/collect"))


async def cancel_bankid_session(session_id: str) -> None:
  """Cancel an active BankID session."""
  await _identity_fetch("DELETE", f"/auth/{session_id}")


async def request_enrichment(session_id: str, types: list[EnrichmentType]) -> EnrichmentResponse:
  """Request enrichment data for a completed session. Must be called within 30 min."""
  body: EnrichmentRequest = {"sessionId": session_id, "types": types}
  return cast(EnrichmentResponse, await _identity_fetch("POST", "/enrichment", body))


async def fetch_enrichment_data(secure_url: str) -> EnrichmentData:
  """Fetch enrichment data from the one-time secure URL. No API key is needed for this call."""
  base_url, _ = _config()
  # A relative path like /api/v1/enrichment/data/{token}.
  url = secure_url if secure_url.startswith("http") else f"{base_url.replace('/api/v1', '', 1)}{secure_url}"
  response = await fetch_module.fetch(url, {"headers": {"Accept": "application/json"}, "signal": AbortSignal.timeout(API_TIMEOUT_MS)})
  if response.status_code == 410:
    raise TICAPIError("Enrichment data expired or already fetched", 410, "TOKEN_EXPIRED")
  if not response.is_success:
    raise TICAPIError(f"Failed to fetch enrichment data: {response.reason_phrase}", response.status_code)
  return cast(EnrichmentData, json.loads(await response.aread()))
