"""The WINT API client (port of src/lib/providers/wint/client.ts with WINT_BASE_URL and WINT_RATE_LIMIT of
wint/config.ts, ported early by import_export.api.04)."""

from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlencode

import httpx

from api.common.js_error import js_slice
from api.migration_providers.provider_http import provider_request, read_json, refused_body, retry_transient
from api.migration_providers.provider_retry import RetryOptions
from api.migration_providers.rate_limiter import RateLimitConfig, TokenBucketRateLimiter, connection_rate_key

WINT_BASE_URL: Final = "https://api.wint.se"
WINT_RATE_LIMIT: Final = RateLimitConfig(max_requests=3, window_ms=1000)

_FETCH_TIMEOUT_MS = 15_000
"""Per attempt, sized for one record. The migration worker passes its own for whole register pages."""
_MAX_ERROR_BODY_CHARS = 300
"""WINT's error bodies can carry customer data and provider errors are logged whole, so only this much is kept."""
_DEFAULT_PAGE_SIZE = 200


class WintApiError(Exception):
  def __init__(self, message: str, status_code: int, body: str | None = None) -> None:
    super().__init__(message)
    self.status_code = status_code
    self.body = None if body is None else js_slice(body, _MAX_ERROR_BODY_CHARS)


_RETRY = RetryOptions(max_attempts=3, initial_delay_ms=1000, should_retry=retry_transient(WintApiError))


async def _refusal(response: httpx.Response) -> WintApiError:
  body = await refused_body(response)
  return WintApiError(f"WINT API error: {response.status_code} {response.reason_phrase}", response.status_code, body)


@dataclass(frozen=True, slots=True)
class WintPage:
  items: list[dict[str, Any]]
  page: int
  """The page the server says it served."""
  total_items: int
  page_size: int


class WintClient:
  def __init__(self, base_url: str | None = None) -> None:
    self._base_url = base_url if base_url is not None else WINT_BASE_URL
    self._rate_limiter = TokenBucketRateLimiter(WINT_RATE_LIMIT, "ratelimit:wint")

  async def get(self, access_token: str, path: str, *, timeout_ms: float | None = None) -> Any:
    return await provider_request(
      self._rate_limiter,
      connection_rate_key(access_token),
      f"{self._base_url}{path}",
      read_json,
      headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json", "Content-Type": "application/json"},
      timeout_ms=_FETCH_TIMEOUT_MS if timeout_ms is None else timeout_ms,
      refusal=_refusal,
      retry=_RETRY,
    )

  async def get_page(self, access_token: str, path: str, *, page: int = 1, page_size: int = _DEFAULT_PAGE_SIZE, timeout_ms: float | None = None) -> WintPage:
    params = urlencode({"Page": page, "NumPerPage": page_size})
    response = await self.get(access_token, f"{path}{'&' if '?' in path else '?'}{params}", timeout_ms=timeout_ms)

    def count(key: str, default: int) -> int:
      value = response.get(key)
      return default if value is None else value

    items = response.get("Items")
    return WintPage(
      items=items if isinstance(items, list) else [],
      page=count("Page", page),
      total_items=count("TotalItems", 0),
      page_size=count("NumPerPage", page_size),
    )

  async def get_paginated(self, access_token: str, path: str, *, page_size: int = _DEFAULT_PAGE_SIZE) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
      result = await self.get_page(access_token, path, page=page, page_size=page_size)
      # Nothing documents that WINT honors `Page`: a server that ignores it serves page 1 for every request.
      if result.page != page:
        raise WintApiError(f"WINT pagination did not honor Page={page} (served {result.page}) for {path}", 502)
      items += result.items
      if not result.items or len(items) >= result.total_items or len(result.items) < result.page_size:
        return items
      page += 1
