"""The Visma eAccounting (Spiris) API client (port of src/lib/providers/visma/client.ts and VISMA_BASE_URL and
VISMA_RATE_LIMIT of visma/config.ts, ported early by import_export.api.03)."""

from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlencode

import httpx

from api.migration_providers.provider_http import provider_request, read_json, refused_body, retry_transient
from api.migration_providers.provider_retry import RetryOptions
from api.migration_providers.rate_limiter import RateLimitConfig, TokenBucketRateLimiter, connection_rate_key

VISMA_BASE_URL: Final = "https://eaccountingapi.vismaonline.com/v2"
VISMA_RATE_LIMIT: Final = RateLimitConfig(max_requests=10, window_ms=1000)

_FETCH_TIMEOUT_MS = 15_000
"""Per attempt, for ordinary reads (an invoice, a customer). Callers reading whole register pages pass their own: a
1000-row supplier invoice page took longer than this on every attempt for one register."""


class VismaApiError(Exception):
  def __init__(self, message: str, status_code: int, body: str | None = None) -> None:
    super().__init__(message)
    self.status_code = status_code
    self.body = body


_RETRY = RetryOptions(max_attempts=3, initial_delay_ms=1000, should_retry=retry_transient(VismaApiError))


async def _refusal(response: httpx.Response) -> VismaApiError:
  body = await refused_body(response)
  return VismaApiError(f"Visma API error: {response.status_code} {response.reason_phrase}", response.status_code, body)


@dataclass(frozen=True, slots=True)
class VismaPage:
  items: list[dict[str, Any]]
  page: int
  total_pages: int
  total_count: int


class VismaClient:
  def __init__(self, base_url: str | None = None) -> None:
    self._base_url = base_url if base_url is not None else VISMA_BASE_URL
    self._rate_limiter = TokenBucketRateLimiter(VISMA_RATE_LIMIT, "ratelimit:visma")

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

  async def get_page(
    self,
    access_token: str,
    path: str,
    *,
    page: int = 1,
    page_size: int | None = None,
    modified_since: str | None = None,
    modified_field: str | None = None,
    timeout_ms: float | None = None,
  ) -> VismaPage:
    """eAccounting paginates with $page/$pagesize (default 50, max 1000). OData's $top/$skip are silently ignored: every
    request then answers page 1, and a fetch of many pages never reaches the rest of the collection."""
    params = {"$page": str(page), "$pagesize": str(100 if page_size is None else page_size)}
    if modified_since and modified_field:
      params["$filter"] = f"{modified_field} gt {modified_since}"
    response = await self.get(access_token, f"{path}{'&' if '?' in path else '?'}{urlencode(params)}", timeout_ms=timeout_ms)
    meta = response.get("Meta") or {}

    def count(key: str, default: int) -> int:
      value = meta.get(key)
      return default if value is None else value

    items = response.get("Data")
    return VismaPage(
      items=items if isinstance(items, list) else [],
      page=page,
      total_pages=count("TotalNumberOfPages", 1),
      total_count=count("TotalNumberOfResults", 0),
    )

  async def get_paginated(
    self, access_token: str, path: str, *, modified_since: str | None = None, modified_field: str | None = None, page_size: int | None = None
  ) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
      result = await self.get_page(access_token, path, page=page, page_size=page_size, modified_since=modified_since, modified_field=modified_field)
      # An empty page means the collection is exhausted whatever Meta claims: trusting a stale page count would append
      # the same rows again.
      if not result.items:
        return items
      items += result.items
      page += 1
      if page > result.total_pages:
        return items
