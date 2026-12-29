"""The Björn Lundén API client (port of src/lib/providers/bjornlunden/client.ts with BL_BASE_URL, BL_RATE_LIMIT and
BL_BATCH_PAGE_SIZE of bjornlunden/config.ts, ported early by import_export.api.04).

Every company is read with our one app token; the company's User-Key says whose books, and is the rate limit's key."""

from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlencode

import httpx

from api.migration_providers.provider_http import provider_request, read_binary, read_json, refused_body, retry_transient
from api.migration_providers.provider_retry import RetryOptions
from api.migration_providers.rate_limiter import RateLimitConfig, TokenBucketRateLimiter, connection_rate_key

BL_BASE_URL: Final = "https://apigateway.blinfo.se/bla-api/v1/sp"
BL_RATE_LIMIT: Final = RateLimitConfig(max_requests=10, window_ms=1000)
BL_BATCH_PAGE_SIZE: Final = 1000
"""Rows per page on the batch endpoints; BL honors every size tried up to 10 000."""

_FETCH_TIMEOUT_MS = 15_000
"""Per attempt, sized for one record. The migration worker passes its own for whole register pages."""
_SIE_FETCH_TIMEOUT_MS = 60_000
"""The SIE export renders a whole fiscal year at BL."""


class BjornLundenApiError(Exception):
  def __init__(self, message: str, status_code: int, body: str | None = None) -> None:
    super().__init__(message)
    self.status_code = status_code
    self.body = body


def is_bjorn_lunden_scope_error(error: object) -> bool:
  """BL's 403 for a company that has not activated our integration: the User-Key is right and the grant is missing. An
  unknown key answers 500 with a body that is not stable, so that verdict is read from the status alone."""
  return isinstance(error, BjornLundenApiError) and error.status_code == 403 and "out of allowed scope" in (error.body or "").lower()


_SHOULD_RETRY = retry_transient(BjornLundenApiError)
_RETRY = RetryOptions(max_attempts=3, initial_delay_ms=1000, should_retry=_SHOULD_RETRY)
_ONCE = RetryOptions(max_attempts=1, initial_delay_ms=1000, should_retry=_SHOULD_RETRY)


async def _refusal(response: httpx.Response) -> BjornLundenApiError:
  body = await refused_body(response)
  return BjornLundenApiError(f"Björn Lunden API error: {response.status_code} {response.reason_phrase}", response.status_code, body)


@dataclass(frozen=True, slots=True)
class BjornLundenPage:
  items: list[dict[str, Any]]
  page: int
  total_pages: int
  total_count: int


class BjornLundenClient:
  def __init__(self, base_url: str | None = None) -> None:
    self._base_url = base_url if base_url is not None else BL_BASE_URL
    self._rate_limiter = TokenBucketRateLimiter(BL_RATE_LIMIT, "ratelimit:bjornlunden")

  async def get(self, access_token: str, user_key: str, path: str, *, retry: bool = True, timeout_ms: float | None = None) -> Any:
    """`retry=False` fails on the first error: a credential probe, where a wrong User-Key answers a 500 that would
    otherwise burn every retry before it is reported."""
    return await provider_request(
      self._rate_limiter,
      connection_rate_key(user_key),
      f"{self._base_url}{path}",
      read_json,
      headers={"Authorization": f"Bearer {access_token}", "User-Key": user_key, "Accept": "application/json"},
      timeout_ms=_FETCH_TIMEOUT_MS if timeout_ms is None else timeout_ms,
      refusal=_refusal,
      retry=_RETRY if retry else _ONCE,
    )

  async def get_page(
    self, access_token: str, user_key: str, relative_path: str, *, page: int = 1, page_size: int = BL_BATCH_PAGE_SIZE, timeout_ms: float | None = None
  ) -> BjornLundenPage:
    """One page of a batch endpoint, which honors `page` and `rows`; a `pageRequested` parameter is silently ignored and
    would answer page 1 forever. The registers (/customer, /supplier) ignore paging and answer one bare array: that is
    the one and only page, not an envelope without `data`."""
    response = await self.get(access_token, user_key, f"{relative_path}?{urlencode({'page': page, 'rows': page_size})}", timeout_ms=timeout_ms)
    if isinstance(response, list):
      return BjornLundenPage(items=response, page=1, total_pages=1, total_count=len(response))

    def count(key: str, default: int) -> int:
      value = response.get(key)
      return default if value is None else value

    items = response.get("data")
    return BjornLundenPage(
      items=items if isinstance(items, list) else [],
      page=count("pageRequested", page),
      total_pages=count("totalPages", 1),
      total_count=count("totalRows", 0),
    )

  async def get_all(self, access_token: str, user_key: str, path: str) -> list[dict[str, Any]]:
    response = await self.get(access_token, user_key, path)
    items = response if isinstance(response, list) else response.get("data")
    return items if isinstance(items, list) else []

  async def get_bytes(self, access_token: str, user_key: str, path: str) -> bytes:
    """A binary resource: the SIE export, raw bytes in the file's own encoding whatever the swagger declares."""
    resource = await provider_request(
      self._rate_limiter,
      connection_rate_key(user_key),
      f"{self._base_url}{path}",
      read_binary,
      headers={"Authorization": f"Bearer {access_token}", "User-Key": user_key},
      timeout_ms=_SIE_FETCH_TIMEOUT_MS,
      refusal=_refusal,
      retry=_RETRY,
    )
    return resource.content

  async def list_financial_years(self, access_token: str, user_key: str) -> list[dict[str, Any]]:
    """Every financial year of the company: `{entityId, id?, fromDate, toDate, open?}`."""
    return await self.get_all(access_token, user_key, "/financialyear")

  async def get_detail(self, access_token: str, user_key: str, path: str) -> Any:
    return await self.get(access_token, user_key, path)
