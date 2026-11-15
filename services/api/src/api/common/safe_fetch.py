"""Guarded outbound `fetch` for URLs a tenant controls (port of lib/http/safe-fetch.ts).

Several server-side paths fetch a URL a company member can write into the database (`woocommerce_connections.
store_url`, `shopify_connections.shop_domain`, `company_settings.logo_url`). A bare fetch of those is a textbook
SSRF: cloud metadata (169.254.169.254), loopback, RFC 1918 ranges, and any 3xx that bounces the request there AFTER
a hostname check passed. This is the one place such fetches go through:

  1. The URL must be http(s). Anything else is refused up front.
  2. Unless the URL's origin is explicitly trusted by the caller (infrastructure the app already talks to, which may
     legitimately be a private address on a self-hosted install), EVERY A/AAAA record of the hostname must be
     publicly routable and the scheme https: `validate_webhook_url` from the webhook dispatcher (events), so there
     is one definition of "safe address". IP-literal hostnames are classified directly, without DNS.
  3. The transport must connect where the check looked. The TS handed `rawUrl` to Node's fetch, which parses it
     with the same WHATWG parser the check used; httpx parses some authorities differently (a backslash ends a
     special URL's authority in WHATWG but not in httpx, so `https://trusted.internal\\@169.254.169.254/` is
     trusted.internal to the check and the metadata address to httpx; numeric and percent-encoded IPv4 forms such
     as `http://2130706433/` are 127.0.0.1 to WHATWG and an unresolvable name to httpx). A URL whose scheme, host
     or port httpx reads differently from WHATWG is refused as `invalid_url` before any check or connect.
  4. Redirects are never followed: `redirect: 'manual'` is forced and any 3xx (or an opaque redirect) is a
     refusal, not a response.

The DNS-rebinding window between validation and connect stays, as in Accounted (a caller that needs pinning uses
the webhook module's pinned transport). Timeouts are the caller's (`signal`); bound the body with
`read_body_with_cap`.
"""

import ipaddress
import math
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from api.common import fetch as fetch_module
from api.common.fetch import FetchInit
from api.common.js_error import error_name
from api.common.whatwg_url import url_hostname, url_origin, url_protocol
from api.webhooks import service as webhooks_service
from api.webhooks.service import DnsResolvers, WebhookUrlValidationReason, WebhookUrlValidationResult

type SafeFetchRefusalReason = WebhookUrlValidationReason | Literal["unsupported_scheme", "redirect_blocked"]


class UnsafeUrlError(Exception):
  """The guard refused to open (or to keep) a connection. Terminal for the URL: retrying does not help, and the
  stored URL should be surfaced to the user as invalid rather than fetched."""

  name = "UnsafeUrlError"
  js_name = "UnsafeUrlError"

  def __init__(self, reason: SafeFetchRefusalReason, detail: str) -> None:
    super().__init__(f"Refused to fetch URL ({reason}): {detail}")
    self.reason: SafeFetchRefusalReason = reason
    self.detail = detail


def is_unsafe_url_error(error: object) -> bool:
  """Name-based, as the TS's (it survives duplicate module instances)."""
  return isinstance(error, BaseException) and error_name(error) == "UnsafeUrlError"


type ValidateUrl = Callable[[str, DnsResolvers | None], Awaitable[WebhookUrlValidationResult]]
type FetchImpl = Callable[[str, FetchInit], Awaitable[httpx.Response]]


@dataclass(frozen=True, slots=True)
class SafeFetchOptions:
  trusted_origins: Sequence[str] = field(default_factory=tuple)
  """Origins (`scheme://host[:port]`) that skip the public-address check: infrastructure the app already talks to.
  Redirect refusal still applies to these."""


@dataclass(frozen=True, slots=True)
class SafeFetchDeps:
  validate_url: ValidateUrl | None = None
  """DNS validation seam. Defaults to the webhook module's validate_webhook_url (looked up at call time)."""
  fetch_impl: FetchImpl | None = None
  """Transport seam. Defaults to api.common.fetch.fetch (looked up at call time)."""


class DnsLookupError(OSError):
  """A resolver failure with a Node `code` ('ENODATA')."""

  def __init__(self, message: str, code: str) -> None:
    super().__init__(message)
    self.code = code


def _literal_resolvers(hostname: str) -> DnsResolvers | None:
  """For an IP-literal hostname, hand the literal to the validator as the single DNS answer of its family (the
  other family has no records), so the address classifier runs on it directly and deterministically."""
  bare = hostname[1:-1] if hostname.startswith("[") and hostname.endswith("]") else hostname
  try:
    family = ipaddress.ip_address(bare).version
  except ValueError:
    return None

  async def literal(_host: str) -> list[str]:
    return [bare]

  async def no_records(_host: str) -> list[str]:
    raise DnsLookupError(f"No records for {bare}", "ENODATA")

  return DnsResolvers(resolve4=literal, resolve6=no_records) if family == 4 else DnsResolvers(resolve4=no_records, resolve6=literal)


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _same_host(whatwg_host: str, httpx_host: str) -> bool:
  bare = whatwg_host[1:-1] if whatwg_host.startswith("[") and whatwg_host.endswith("]") else whatwg_host
  try:
    return ipaddress.ip_address(bare) == ipaddress.ip_address(httpx_host)
  except ValueError:
    return bare == httpx_host


def _transport_agrees(raw_url: str, scheme: str, hostname: str) -> bool:
  """Whether httpx would connect to the scheme, host and port that WHATWG (Node's parser, the one the check reads)
  gives for `raw_url`."""
  try:
    parsed = httpx.URL(raw_url)
    httpx_host = parsed.raw_host.decode("ascii").lower()
  except (httpx.InvalidURL, UnicodeError, ValueError, TypeError):
    return False
  origin = url_origin(raw_url) or ""
  authority = origin.split("://", 1)[1] if "://" in origin else ""
  whatwg_port = int(authority.rsplit(":", 1)[1]) if not authority.endswith("]") and ":" in authority else _DEFAULT_PORTS[scheme]
  httpx_port = parsed.port if parsed.port is not None else _DEFAULT_PORTS.get(parsed.scheme)
  return parsed.scheme == scheme and httpx_port == whatwg_port and _same_host(hostname, httpx_host)


def _is_trusted_origin(origin: str, trusted_origins: Sequence[str]) -> bool:
  if not trusted_origins:
    return False
  return any(url_origin(entry) == origin for entry in trusted_origins)


def _is_redirect_response(res: Any) -> bool:
  if getattr(res, "type", None) == "opaqueredirect":
    return True
  status = getattr(res, "status_code", None)
  if status is None:
    status = getattr(res, "status", 0)
  return 300 <= status < 400


async def _discard_body(res: Any) -> None:
  try:
    await res.aclose()
  except Exception:
    pass


async def safe_fetch(
  raw_url: str,
  init: FetchInit | None = None,
  options: SafeFetchOptions | None = None,
  deps: SafeFetchDeps | None = None,
) -> httpx.Response:
  """Fetch `raw_url` only if it is safe to connect to, never following redirects. Raises UnsafeUrlError on refusal;
  transport errors propagate unchanged so callers keep their retry semantics for the network-blip case."""
  init = init or {}
  options = options or SafeFetchOptions()
  deps = deps or SafeFetchDeps()
  validate_url = deps.validate_url or webhooks_service.validate_webhook_url
  fetch_impl = deps.fetch_impl or fetch_module.fetch

  protocol = url_protocol(raw_url)
  if protocol is None:
    raise UnsafeUrlError("invalid_url", "URL did not parse.")
  if protocol not in ("https:", "http:"):
    raise UnsafeUrlError("unsupported_scheme", f"Only http(s) URLs can be fetched (got {protocol}).")
  hostname = url_hostname(raw_url) or ""
  if not _transport_agrees(raw_url, protocol[:-1], hostname):
    raise UnsafeUrlError("invalid_url", "The URL's host or port reads differently to the HTTP client than to the URL parser.")

  if not _is_trusted_origin(url_origin(raw_url) or "", options.trusted_origins):
    validation = await validate_url(raw_url, _literal_resolvers(hostname))
    if not validation.ok:
      raise UnsafeUrlError(validation.reason, validation.detail)  # type: ignore[union-attr]

  response = await fetch_impl(raw_url, {**init, "redirect": "manual"})

  if _is_redirect_response(response):
    await _discard_body(response)
    status = getattr(response, "status_code", None) or getattr(response, "status", 0)
    raise UnsafeUrlError("redirect_blocked", f"{hostname} answered {status or 'with a redirect'}; redirects are never followed.")

  return response


_JS_DECIMAL = re.compile(r"[+-]?(?:Infinity|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)")
_JS_RADIX = re.compile(r"0([xXoObB])([0-9a-fA-F]+)")


def _js_number(text: str) -> float:
  """`Number(text)` for a header value: trimmed, '' is 0, 0x/0o/0b literals, anything else not numeric NaN."""
  stripped = text.strip()
  if stripped == "":
    return 0.0
  radix = _JS_RADIX.fullmatch(stripped)
  if radix:
    try:
      return float(int(radix.group(2), {"x": 16, "o": 8, "b": 2}[radix.group(1).lower()]))
    except ValueError:
      return math.nan
  if _JS_DECIMAL.fullmatch(stripped):
    return float(stripped.replace("Infinity", "inf"))
  return math.nan


async def read_body_with_cap(res: httpx.Response, max_bytes: int) -> bytes | None:
  """Read a response body, refusing anything over `max_bytes`: the declared Content-Length first (no bytes read),
  then a running total while streaming, so a host that lies about (or omits) the length is cut off at the cap. None
  when the cap is exceeded; the body is closed in that case."""
  declared = _js_number(res.headers.get("content-length") or "")
  if math.isfinite(declared) and declared > max_bytes:
    await _discard_body(res)
    return None

  if hasattr(res, "_content"):
    # Already read (a test double built with content=..., or a caller that read it): a whole read with a post-hoc
    # check, the TS's non-streaming fallback.
    body = res.content
    return None if len(body) > max_bytes else body

  chunks: list[bytes] = []
  total = 0
  async for chunk in res.aiter_bytes():
    total += len(chunk)
    if total > max_bytes:
      await _discard_body(res)
      return None
    chunks.append(chunk)
  return b"".join(chunks)
