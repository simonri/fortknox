"""What the Kivra and Billo clients share (port of src/lib/digital-mailboxes/http.ts): one request helper with a deadline and a typed
error, and a token cache for their OAuth-style tokens.

The error never carries a response body that could hold personal data: the message is the status and the provider's short reason only."""

import asyncio
import base64
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlencode

import httpx

from api.common.fetch import FetchInit
from api.common.fetch_with_timeout import FetchWithTimeoutOptions, fetch_with_timeout, is_timeout_error
from api.common.js_error import error_message, js_slice, js_str
from api.common.js_json import js_stringify, js_to_number, json_parse
from api.common.zod import js_trim
from api.notifications.digital_mailboxes.types import DigitalMailboxProviderId

DIGITAL_MAILBOX_TIMEOUT_MS = 20_000

# A token is renewed this long before the provider's expiry.
_EXPIRY_MARGIN_MS = 60_000
_DEFAULT_TOKEN_SECONDS = 300

type DigitalMailboxErrorKind = Literal["auth", "not_found", "conflict", "rejected", "rate_limited", "unavailable", "network"]


class DigitalMailboxApiError(Exception):
  """A failed call to Kivra or Billo. `provider_code` is the provider's own error code (Billo errorCode, Kivra code), when it sent
  one; the message never carries a response body."""

  def __init__(
    self, provider: DigitalMailboxProviderId, kind: DigitalMailboxErrorKind, message: str, status: int | None = None, provider_code: str | None = None
  ) -> None:
    super().__init__(message)
    self.provider = provider
    self.kind = kind
    self.status = status
    self.provider_code = provider_code


def error_kind_for_status(status: int) -> DigitalMailboxErrorKind:
  if status in (401, 403):
    return "auth"
  if status == 404:
    return "not_found"
  if status == 409:
    return "conflict"
  if status == 429:
    return "rate_limited"
  return "unavailable" if status >= 500 else "rejected"


@dataclass(frozen=True, slots=True)
class ProviderResponse:
  status: int
  headers: httpx.Headers
  # Parsed JSON, or None for an empty or non-JSON body.
  json: Any

  @property
  def fields(self) -> dict[str, Any]:
    """The JSON object's fields; none when the body is not an object."""
    return self.json if isinstance(self.json, dict) else {}


def _short_reason(body: Any) -> tuple[str | None, str | None]:
  """The provider's short reason and code out of an error body, without echoing the whole body."""
  if not isinstance(body, dict):
    return None, None
  # Billo ProblemDetails puts the actionable sentence in title, validation in detail.
  candidates = (body.get(key) for key in ("title", "detail", "short_message", "long_message", "message", "error_description", "error"))
  reason = next((value for value in candidates if isinstance(value, str) and js_trim(value)), None)
  code = body.get("errorCode") if body.get("errorCode") is not None else body.get("code")
  return js_slice(js_trim(reason), 200) if reason else None, None if code is None else js_slice(js_str(code), 40)


async def _read_json(response: httpx.Response) -> Any:
  await response.aread()
  body = response.content.decode("utf-8-sig", errors="replace")
  if not body:
    return None
  try:
    return json_parse(body)
  except ValueError:
    return None


async def _request(provider: DigitalMailboxProviderId, url: str, init: FetchInit, description: str) -> httpx.Response:
  try:
    return await fetch_with_timeout(
      url, {**init, "redirect": "error"}, FetchWithTimeoutOptions(timeout_ms=DIGITAL_MAILBOX_TIMEOUT_MS, description=f"{provider} {description}")
    )
  except Exception as err:
    reason = "timed out" if is_timeout_error(err) else error_message(err)
    raise DigitalMailboxApiError(provider, "network", f"{description}: {reason}") from err


async def provider_request(
  provider: DigitalMailboxProviderId,
  *,
  method: Literal["GET", "POST", "PATCH", "PUT", "DELETE"],
  url: str,
  description: str,
  headers: Mapping[str, str] | None = None,
  json: Any = None,
  form: Mapping[str, str] | None = None,
) -> ProviderResponse:
  """One request to a provider, with a JSON or a form body. `description` is what errors and logs call it. A non-2xx answer raises
  DigitalMailboxApiError with the kind a caller decides on (auth, not found, conflict, ...)."""
  sent = {"accept": "application/json", **(headers or {})}
  body: str | None = None
  if json is not None:
    sent["content-type"] = "application/json"
    body = js_stringify(json)
  elif form is not None:
    sent["content-type"] = "application/x-www-form-urlencoded"
    body = urlencode(form)

  response = await _request(provider, url, {"method": method, "headers": sent, "body": body}, description)
  answer = await _read_json(response)
  if not response.is_success:
    reason, code = _short_reason(answer)
    message = f"{description} answered {response.status_code}{f': {reason}' if reason else ''}"
    raise DigitalMailboxApiError(provider, error_kind_for_status(response.status_code), message, response.status_code, code)
  return ProviderResponse(response.status_code, response.headers, answer)


async def provider_download(provider: DigitalMailboxProviderId, url: str, headers: Mapping[str, str], description: str) -> tuple[bytes, str | None]:
  """A binary download from the provider's own API (Kivra parts): the bytes and the content type."""
  response = await _request(provider, url, {"method": "GET", "headers": dict(headers)}, description)
  if not response.is_success:
    await response.aclose()
    raise DigitalMailboxApiError(provider, error_kind_for_status(response.status_code), f"{description} answered {response.status_code}", response.status_code)
  return await response.aread(), response.headers.get("content-type")


@dataclass(frozen=True, slots=True)
class IssuedToken:
  token: str
  expires_in_seconds: float


def token_lifetime(value: Any) -> float:
  """`Number(expiresIn)` of a token answer: NaN when it carried none."""
  if isinstance(value, str):
    return js_to_number(value)
  return float(value) if isinstance(value, int | float) else math.nan


class TokenCache:
  """A token per process, renewed before it expires. Concurrent callers share one issuance instead of each asking the provider."""

  def __init__(self, issue: Callable[[], Awaitable[IssuedToken]], now_ms: Callable[[], float] = lambda: time.time() * 1000) -> None:
    self._issue = issue
    self._now_ms = now_ms
    self._cached: tuple[str, float] | None = None
    self._inflight: asyncio.Task[str] | None = None

  async def get(self) -> str:
    if self._cached and self._cached[1] - _EXPIRY_MARGIN_MS > self._now_ms():
      return self._cached[0]
    if self._inflight is None:
      self._inflight = asyncio.create_task(self._renew())
    # Shielded: a caller that is cancelled does not cancel the token the others wait for.
    return await asyncio.shield(self._inflight)

  async def _renew(self) -> str:
    try:
      issued = await self._issue()
      seconds = issued.expires_in_seconds
      if not math.isfinite(seconds) or seconds <= 0:
        seconds = _DEFAULT_TOKEN_SECONDS
      self._cached = (issued.token, self._now_ms() + seconds * 1000)
      return issued.token
    finally:
      self._inflight = None

  def invalidate(self) -> None:
    """Drop the cached token: after a 401, or after a scope change (a new tenant)."""
    self._cached = None


async def with_token[T](tokens: TokenCache, call: Callable[[str], Awaitable[T]]) -> T:
  """Run `call` with a token; on a 401, drop the token and try once more with a fresh one (an expired or scope-stale token, never a
  bad key: the second refusal is raised)."""
  try:
    return await call(await tokens.get())
  except DigitalMailboxApiError as err:
    if err.kind != "auth" or err.status != 401:
      raise
  tokens.invalidate()
  return await call(await tokens.get())


def to_base64(content: bytes) -> str:
  """Base64 of bytes, for the JSON bodies both providers take files in."""
  return base64.b64encode(content).decode("ascii")
