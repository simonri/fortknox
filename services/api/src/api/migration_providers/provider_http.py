"""The request every provider client makes: a permit in the connection's window, the fetch inside the execution budget, a
typed error for a refusal, retried with backoff (what src/lib/providers/{fortnox,bokio,visma}/client.ts each spell out)."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, NamedTuple

import httpx

from api.common.abort import AbortSignal
from api.common.execution_budget import fetch_in_execution_budget
from api.common.fetch_with_timeout import is_timeout_error
from api.common.js_json import json_parse
from api.migration_providers.provider_retry import RetryOptions, with_retry
from api.migration_providers.provider_text import clean_provider_payload
from api.migration_providers.rate_limiter import TokenBucketRateLimiter


class BinaryResource(NamedTuple):
  content: bytes
  content_type: str | None


async def read_json(response: httpx.Response) -> Any:
  """The parsed JSON body, cleaned of control characters."""
  return clean_provider_payload(json_parse(await response.aread()))


async def read_binary(response: httpx.Response) -> BinaryResource:
  return BinaryResource(await response.aread(), response.headers.get("Content-Type"))


async def refused_body(response: httpx.Response) -> str:
  """The text of a refusal, empty when it cannot be read."""
  try:
    return (await response.aread()).decode("utf-8-sig", errors="replace")
  except Exception:
    return ""


def retry_transient(error_type: type[Exception]) -> Callable[[Exception, int], bool]:
  """Retry a timeout, and an answer of `error_type` that is a 429 or a 5xx."""

  def should_retry(error: Exception, _attempt: int) -> bool:
    if is_timeout_error(error):
      return True
    status: int | None = getattr(error, "status_code", None) if isinstance(error, error_type) else None
    return status is not None and (status == 429 or status >= 500)

  return should_retry


async def provider_request[T](
  limiter: TokenBucketRateLimiter,
  rate_key: str,
  url: str,
  read: Callable[[httpx.Response], Awaitable[T]],
  *,
  headers: Mapping[str, str],
  timeout_ms: float,
  refusal: Callable[[httpx.Response], Awaitable[Exception]],
  retry: RetryOptions,
) -> T:
  """`timeout_ms` is per attempt; `read` consumes the body inside it."""

  async def attempt() -> T:
    await limiter.acquire(rate_key)
    response = await fetch_in_execution_budget(url, {"headers": headers, "signal": AbortSignal.timeout(timeout_ms)})
    if not response.is_success:
      raise await refusal(response)
    return await read(response)

  return await with_retry(attempt, retry)
