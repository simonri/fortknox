"""The Briox API client (port of src/lib/providers/briox/client.ts with BRIOX_BASE_URL and BRIOX_RATE_LIMIT of
briox/config.ts, ported early by import_export.api.04)."""

from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlencode

import httpx

from api.common.dates import today_iso_stockholm
from api.migration_providers.provider_dto import nested
from api.migration_providers.provider_http import provider_request, read_binary, read_json, refused_body, retry_transient
from api.migration_providers.provider_retry import RetryOptions
from api.migration_providers.rate_limiter import RateLimitConfig, TokenBucketRateLimiter, connection_rate_key

BRIOX_BASE_URL: Final = "https://api-se.briox.services/v2"
BRIOX_RATE_LIMIT: Final = RateLimitConfig(max_requests=10, window_ms=1000)

_FETCH_TIMEOUT_MS = 15_000
"""Per attempt, sized for one record. The migration worker passes its own for whole register pages."""


class BrioxApiError(Exception):
  def __init__(self, message: str, status_code: int, body: str | None = None) -> None:
    super().__init__(message)
    self.status_code = status_code
    self.body = body


_RETRY = RetryOptions(max_attempts=3, initial_delay_ms=1000, should_retry=retry_transient(BrioxApiError))


async def _refusal(response: httpx.Response) -> BrioxApiError:
  body = await refused_body(response)
  return BrioxApiError(f"Briox API error: {response.status_code} {response.reason_phrase}", response.status_code, body)


@dataclass(frozen=True, slots=True)
class BrioxPage:
  items: list[dict[str, Any]]
  page: int
  total_pages: int
  total_count: int


class BrioxClient:
  def __init__(self, base_url: str | None = None) -> None:
    self._base_url = base_url if base_url is not None else BRIOX_BASE_URL
    self._rate_limiter = TokenBucketRateLimiter(BRIOX_RATE_LIMIT, "ratelimit:briox")

  async def get(self, access_token: str, path: str, *, timeout_ms: float | None = None) -> Any:
    """The Authorization header carries the raw access token: Briox's scheme is an API key, not a bearer token."""
    return await provider_request(
      self._rate_limiter,
      connection_rate_key(access_token),
      f"{self._base_url}{path}",
      read_json,
      headers={"Authorization": access_token, "Accept": "application/json", "Content-Type": "application/json"},
      timeout_ms=_FETCH_TIMEOUT_MS if timeout_ms is None else timeout_ms,
      refusal=_refusal,
      retry=_RETRY,
    )

  async def get_bytes(self, access_token: str, path: str) -> bytes:
    """A binary resource: the SIE export, raw bytes in CP437, Windows-1252 or UTF-8."""
    resource = await provider_request(
      self._rate_limiter,
      connection_rate_key(access_token),
      f"{self._base_url}{path}",
      read_binary,
      headers={"Authorization": access_token},
      timeout_ms=_FETCH_TIMEOUT_MS,
      refusal=_refusal,
      retry=_RETRY,
    )
    return resource.content

  async def get_page(
    self,
    access_token: str,
    path: str,
    list_key: str,
    *,
    page: int = 1,
    page_size: int | None = None,
    from_modified_date: str | None = None,
    timeout_ms: float | None = None,
  ) -> BrioxPage:
    params = {
      "page": str(page),
      **({"limit": str(page_size)} if page_size else {}),
      **({"frommodifieddate": from_modified_date} if from_modified_date else {}),
    }
    response = await self.get(access_token, f"{path}{'&' if '?' in path else '?'}{urlencode(params)}", timeout_ms=timeout_ms)
    data = response.get("data") if isinstance(response, dict) else None
    named = data if isinstance(data, dict) else {}
    meta = nested(named, "metainformation")

    def count(key: str, default: int) -> int:
      value = meta.get(key)
      return default if value is None else value

    items = named.get(list_key) if list_key else data
    return BrioxPage(
      items=items if isinstance(items, list) else [],
      page=count("current_page", page),
      total_pages=count("total_pages", 1),
      total_count=count("total_count", 0),
    )

  async def get_paginated(
    self, access_token: str, path: str, list_key: str, *, from_modified_date: str | None = None, page_size: int | None = None
  ) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
      result = await self.get_page(access_token, path, list_key, page=page, page_size=page_size, from_modified_date=from_modified_date)
      items += result.items
      page += 1
      if page > result.total_pages:
        return items

  async def list_financial_years(self, access_token: str) -> list[dict[str, str]]:
    """Every financial year registered in Briox, oldest first: `{id, fromdate, todate}`."""
    response = await self.get(access_token, "/financialyear")
    return (nested(response, "data") if isinstance(response, dict) else {}).get("financialyears") or []

  async def get_current_financial_year(self, access_token: str) -> str:
    """The id of the last completed year, or the first year when none is completed."""
    years = await self.list_financial_years(access_token)
    if not years:
      raise BrioxApiError("No financial years found in Briox", 404)
    today = today_iso_stockholm()
    completed = [year for year in years if year["todate"] < today]
    return completed[-1]["id"] if completed else years[0]["id"]
