"""The Fortnox API client: rate limited per connection, retried, every request inside the execution budget (port of
src/lib/providers/fortnox/client.ts, ported early by import_export.api.03; its error type and the reading of a refusal are
in provider_errors)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final, NamedTuple
from urllib.parse import urlencode

import httpx

from api.common.abort import AbortSignal
from api.common.execution_budget import fetch_in_execution_budget
from api.common.fetch_with_timeout import is_timeout_error
from api.common.js_json import json_parse
from api.migration_providers.provider_errors import FortnoxApiError, fortnox_retry_after
from api.migration_providers.provider_retry import RetryOptions, with_retry
from api.migration_providers.provider_text import clean_provider_payload
from api.migration_providers.rate_limiter import RateLimitConfig, TokenBucketRateLimiter, connection_rate_key

FORTNOX_BASE_URL: Final = "https://api.fortnox.se/3"
FORTNOX_RATE_LIMIT: Final = RateLimitConfig(max_requests=4, window_ms=1000)

_FETCH_TIMEOUT_MS = 15_000
"""Per attempt, sized for one record. The migration worker passes its own for whole register pages."""


def _is_retryable_error(error: Exception, _attempt: int) -> bool:
  if is_timeout_error(error):
    return True
  return isinstance(error, FortnoxApiError) and (error.status_code == 429 or error.status_code >= 500)


def _retry_after_ms(error: Exception, _attempt: int) -> float | None:
  return (error.retry_after_ms or None) if isinstance(error, FortnoxApiError) else None


_RETRY = RetryOptions(max_attempts=6, initial_delay_ms=2000, max_delay_ms=60_000, should_retry=_is_retryable_error, get_delay_ms=_retry_after_ms)


async def _refusal(response: httpx.Response) -> FortnoxApiError:
  try:
    body = (await response.aread()).decode("utf-8-sig", errors="replace")
  except Exception:
    body = ""
  seconds = fortnox_retry_after(response.headers.get("Retry-After")) if response.status_code == 429 else None
  return FortnoxApiError(
    f"Fortnox API error: {response.status_code} {response.reason_phrase}",
    response.status_code,
    body,
    None if seconds is None else seconds * 1000,
  )


class BinaryResource(NamedTuple):
  content: bytes
  content_type: str | None


@dataclass(frozen=True, slots=True)
class FortnoxPage:
  items: list[dict[str, Any]]
  page: int
  total_pages: int
  total_count: int


class FortnoxClient:
  def __init__(self, base_url: str | None = None) -> None:
    self._base_url = base_url if base_url is not None else FORTNOX_BASE_URL
    self._rate_limiter = TokenBucketRateLimiter(FORTNOX_RATE_LIMIT, "ratelimit:fortnox")

  async def _request[T](
    self, access_token: str, path: str, read: Callable[[httpx.Response], Awaitable[T]], *, headers: dict[str, str] | None = None, timeout_ms: float
  ) -> T:
    async def attempt() -> T:
      await self._rate_limiter.acquire(connection_rate_key(access_token))
      response = await fetch_in_execution_budget(
        f"{self._base_url}{path}",
        {"headers": {"Authorization": f"Bearer {access_token}", **(headers or {})}, "signal": AbortSignal.timeout(timeout_ms)},
      )
      if not response.is_success:
        raise await _refusal(response)
      return await read(response)

    return await with_retry(attempt, _RETRY)

  async def get(self, access_token: str, path: str, *, timeout_ms: float | None = None) -> Any:
    """The parsed JSON body, cleaned of control characters."""

    async def read(response: httpx.Response) -> Any:
      return clean_provider_payload(json_parse(await response.aread()))

    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    return await self._request(access_token, path, read, headers=headers, timeout_ms=_FETCH_TIMEOUT_MS if timeout_ms is None else timeout_ms)

  async def get_bytes(self, access_token: str, path: str) -> bytes:
    """A binary resource. Used for the SIE export: its raw bytes go through the encoding detection, since decoding CP437 as
    UTF-8 loses å, ä and ö."""
    return (await self.get_binary(access_token, path)).content

  async def get_binary(self, access_token: str, path: str) -> BinaryResource:
    """A binary resource with its declared content type."""

    async def read(response: httpx.Response) -> BinaryResource:
      return BinaryResource(await response.aread(), response.headers.get("Content-Type"))

    return await self._request(access_token, path, read, timeout_ms=_FETCH_TIMEOUT_MS)

  async def get_page(
    self,
    access_token: str,
    path: str,
    list_key: str,
    *,
    page: int = 1,
    page_size: int | None = None,
    last_modified: str | None = None,
    timeout_ms: float | None = None,
  ) -> FortnoxPage:
    params = {"page": str(page), **({"limit": str(page_size)} if page_size else {}), **({"lastmodified": last_modified} if last_modified else {})}
    response = await self.get(access_token, f"{path}{'&' if '?' in path else '?'}{urlencode(params)}", timeout_ms=timeout_ms)
    meta = response.get("MetaInformation") or {}

    def count(key: str, default: int) -> int:
      value = meta.get(key)
      return default if value is None else value

    items = response.get(list_key)
    return FortnoxPage(
      items=items if isinstance(items, list) else [],
      page=count("@CurrentPage", 1),
      total_pages=count("@TotalPages", 1),
      total_count=count("@TotalResources", 0),
    )

  async def get_paginated(
    self, access_token: str, path: str, list_key: str, *, last_modified: str | None = None, page_size: int | None = None
  ) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
      result = await self.get_page(access_token, path, list_key, page=page, page_size=page_size, last_modified=last_modified)
      items += result.items
      page += 1
      if page > result.total_pages:
        return items
