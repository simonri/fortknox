"""The Bokio API client (port of src/lib/providers/bokio/client.ts and BOKIO_BASE_URL and BOKIO_RATE_LIMIT of
bokio/config.ts, ported early by import_export.api.03; its error type and the price plan refusal are in provider_errors)."""

import re
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlencode

import httpx

from api.common.js_error import js_slice, js_str, js_trim
from api.common.js_json import js_stringify, json_parse
from api.common.logger import create_logger
from api.mailer.community_templates import encode_uri_component
from api.migration_providers.provider_errors import BokioApiError
from api.migration_providers.provider_http import BinaryResource, provider_request, read_binary, read_json, refused_body, retry_transient
from api.migration_providers.provider_retry import RetryOptions
from api.migration_providers.rate_limiter import RateLimitConfig, TokenBucketRateLimiter, connection_rate_key

log = create_logger("bokio-client")

BOKIO_BASE_URL: Final = "https://api.bokio.se/v1"
BOKIO_RATE_LIMIT: Final = RateLimitConfig(max_requests=5, window_ms=1000)

_FETCH_TIMEOUT_MS = 15_000
"""Per attempt, sized for one record. The migration worker passes its own for whole register pages."""

_RETRY = RetryOptions(max_attempts=3, initial_delay_ms=1000, should_retry=retry_transient(BokioApiError))


class BokioResponseError(Exception):
  """Bokio answered, but not with what the endpoint documents."""


def normalize_bokio_access_token(access_token: str) -> str:
  """Accept either the integration token itself or a copied Authorization value. Only surrounding whitespace and one
  explicit Bearer scheme are removed: internal token characters are left untouched."""
  return js_trim(re.sub(r"^Bearer\s+", "", js_trim(access_token), flags=re.IGNORECASE))


def _looks_like_bokio_company(value: Any) -> bool:
  return isinstance(value, dict) and any(isinstance(value.get(key), str) for key in ("id", "name", "organizationNumber"))


def unwrap_bokio_company_information(body: Any) -> dict[str, Any] | None:
  """The company object of a company-information response, or None. When the documented `companyInformation` envelope is
  present the company must be inside it (a malformed envelope is rejected, never bypassed via outer fields); otherwise
  the flat object the live API returns is accepted. Either way it must carry an identifying field."""
  if not isinstance(body, dict):
    return None
  company = body.get("companyInformation") if "companyInformation" in body else body
  return company if _looks_like_bokio_company(company) else None


def bokio_error_code(body: str | None) -> str | None:
  """The machine-readable code from a Bokio error body (`error` or `code`), or None. Only an identifier-shaped value is
  returned, never the message or anything else from the body, so the result is safe to log."""
  if not body:
    return None
  try:
    parsed = json_parse(body)
  except (ValueError, RecursionError):
    return None
  if not isinstance(parsed, dict):
    return None
  for key in ("error", "code"):
    value = parsed.get(key)
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value):
      return value
  return None


async def _refusal(response: httpx.Response) -> BokioApiError:
  body = await refused_body(response)
  return BokioApiError(f"Bokio API error: {response.status_code} {response.reason_phrase}", response.status_code, body)


@dataclass(frozen=True, slots=True)
class BokioPage:
  items: list[dict[str, Any]]
  page: int
  total_pages: int
  total_count: int


_PAGE_KEYS = ("totalItems", "totalPages", "currentPage", "items", "data")


class BokioClient:
  def __init__(self, base_url: str | None = None) -> None:
    self._base_url = base_url if base_url is not None else BOKIO_BASE_URL
    self._rate_limiter = TokenBucketRateLimiter(BOKIO_RATE_LIMIT, "ratelimit:bokio")

  async def get(self, access_token: str, path: str, *, timeout_ms: float | None = None) -> Any:
    return await provider_request(
      self._rate_limiter,
      connection_rate_key(access_token),
      f"{self._base_url}{path}",
      read_json,
      headers={"Authorization": f"Bearer {normalize_bokio_access_token(access_token)}", "Accept": "application/json"},
      timeout_ms=_FETCH_TIMEOUT_MS if timeout_ms is None else timeout_ms,
      refusal=_refusal,
      retry=_RETRY,
    )

  async def get_page(
    self,
    access_token: str,
    company_id: str,
    relative_path: str,
    *,
    page: int = 1,
    page_size: int = 50,
    query: str | None = None,
    timeout_ms: float | None = None,
  ) -> BokioPage:
    """One page of a list endpoint: `{items, totalItems, totalPages, currentPage}`, `data` in place of `items` on some."""
    params = {"page": str(page), "pageSize": str(page_size), **({"query": query} if query else {})}
    body = await self.get(access_token, f"/companies/{company_id}{relative_path}?{urlencode(params)}", timeout_ms=timeout_ms)
    # A bare list has none of the page's fields: its indexes are the unexpected keys logged below.
    response = body if isinstance(body, dict) else {str(i): item for i, item in enumerate(body)} if isinstance(body, list) else {}

    def count(key: str, default: int) -> int:
      value = response.get(key)
      return default if value is None else value

    items: list[dict[str, Any]] = next((response[key] for key in ("items", "data") if isinstance(response.get(key), list)), [])
    result = BokioPage(items=items, page=count("currentPage", page), total_pages=count("totalPages", 1), total_count=count("totalItems", 0))
    emptied = not items and result.total_count > 0
    log.info(
      f"getPage {relative_path} page={result.page}/{result.total_pages}: {len(items)} items (totalCount={result.total_count})"
      + (f"; WARNING: 0 items despite totalCount={result.total_count}, raw keys: {', '.join(response)}" if emptied else "")
    )
    unexpected = [] if items else [key for key in response if key not in _PAGE_KEYS]
    if unexpected:
      values = ", ".join(f"{key}={_excerpt(response[key])}" for key in unexpected)
      log.warn(f"Unexpected response keys for {relative_path}: {', '.join(unexpected)}. Values: {values}")
    return result

  async def get_all(self, access_token: str, company_id: str, relative_path: str) -> list[dict[str, Any]]:
    """A list endpoint without pages (the chart of accounts): a bare array, or one under `items`."""
    response = await self.get(access_token, f"/companies/{company_id}{relative_path}")
    items = response if isinstance(response, list) else response.get("items")
    return items if isinstance(items, list) else []

  async def get_detail(self, access_token: str, company_id: str, relative_path: str) -> Any:
    """A single resource; Bokio returns the object without a wrapper."""
    return await self.get(access_token, f"/companies/{company_id}{relative_path}")

  async def get_bytes(self, access_token: str, company_id: str, relative_path: str) -> BinaryResource:
    """A binary resource (an uploaded receipt). Bokio serves `/uploads/{id}/download` as application/octet-stream, so the
    declared type must come from the upload's own `contentType`, not from this one."""
    return await provider_request(
      self._rate_limiter,
      connection_rate_key(access_token),
      f"{self._base_url}/companies/{company_id}{relative_path}",
      read_binary,
      headers={"Authorization": f"Bearer {normalize_bokio_access_token(access_token)}"},
      timeout_ms=_FETCH_TIMEOUT_MS,
      refusal=_refusal,
      retry=_RETRY,
    )

  async def get_company(self, access_token: str, company_id: str) -> dict[str, Any] | None:
    """Probe one company through company-information; None when Bokio does not know it. The published spec wraps the body
    in `companyInformation`, the live API answers it flat: both are accepted, so a valid token is never reported as a
    failure because the two disagree."""
    try:
      response = await self.get(access_token, f"/companies/{encode_uri_component(js_trim(company_id))}/company-information")
    except BokioApiError as error:
      if error.status_code == 404:
        return None
      raise
    company = unwrap_bokio_company_information(response)
    if company is None:
      raise BokioResponseError("Bokio company-information response contains no company object")
    return company


def _excerpt(value: Any) -> str:
  return js_slice(js_stringify(value), 200) if isinstance(value, dict | list) or value is None else js_str(value)
