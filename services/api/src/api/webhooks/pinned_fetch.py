"""Pinned-IP HTTPS POST for webhook dispatch (port of src/lib/webhooks/pinned-fetch.ts).

Closes the DNS-rebinding window between the URL guard's validation and the request: the socket is opened against the
address validated a moment before, with the original hostname carried in the TLS SNI extension (so the receiver's
certificate still matches, and is verified against that hostname) and in the HTTP Host header (so vhost routing still
works). The request never re-resolves DNS.

The TS used node:https.request; this uses httpx with the pinned IP in the URL, an explicit Host header and httpcore's
`sni_hostname` request extension (DECISIONS 2026-11-15, events.api.01). One fresh connection per call, no redirects
followed, a byte cap on the captured body, an idle timeout plus a wall-clock cap.

Seams for tests: `validate_url` (DNS validation) and `transport` (an httpx transport, e.g. httpx.MockTransport).
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Literal

import httpx

from api.common.whatwg_url import url_hostname, url_origin, url_pathname, url_protocol, url_search
from api.webhooks import service as url_guard
from api.webhooks.service import WebhookUrlValidationResult


@dataclass(frozen=True, slots=True)
class PinnedOk:
  status: int
  headers: dict[str, str]
  body: str
  body_truncated: bool
  pinned_address: str
  kind: Literal["ok"] = "ok"


@dataclass(frozen=True, slots=True)
class PinnedUnsafeUrl:
  reason: str
  detail: str
  pinned_address: None = None
  kind: Literal["unsafe_url"] = "unsafe_url"


@dataclass(frozen=True, slots=True)
class PinnedRedirectBlocked:
  status: int
  detail: str
  pinned_address: str
  kind: Literal["redirect_blocked"] = "redirect_blocked"


@dataclass(frozen=True, slots=True)
class PinnedTimeout:
  detail: str
  pinned_address: str
  kind: Literal["timeout"] = "timeout"


@dataclass(frozen=True, slots=True)
class PinnedTransportError:
  detail: str
  pinned_address: str | None
  kind: Literal["transport_error"] = "transport_error"


type PinnedFetchResult = PinnedOk | PinnedUnsafeUrl | PinnedRedirectBlocked | PinnedTimeout | PinnedTransportError


@dataclass(frozen=True, slots=True)
class PinnedFetchInit:
  method: str
  headers: dict[str, str]
  body: str
  timeout_ms: int
  max_response_bytes: int
  """Max bytes captured from the response body: long error pages get truncated."""


type ValidateUrl = Callable[[str], Awaitable[WebhookUrlValidationResult]]


@dataclass(frozen=True, slots=True)
class PinnedFetchDeps:
  validate_url: ValidateUrl | None = None
  """DNS validation seam. Defaults to the URL guard's validate_webhook_url."""
  transport: httpx.AsyncBaseTransport | None = None
  """Raw HTTPS transport seam. Defaults to a fresh httpx.AsyncHTTPTransport per call."""


type PinnedFetch = Callable[[str, PinnedFetchInit], Awaitable[PinnedFetchResult]]


def _port_of(raw_url: str) -> int:
  origin = url_origin(raw_url) or ""
  authority = origin.split("://", 1)[1] if "://" in origin else ""
  if authority.endswith("]") or ":" not in authority:
    return 443
  return int(authority.rsplit(":", 1)[1])


def _path_and_search(raw_url: str) -> str | None:
  """`parsed.pathname + parsed.search` from the same WHATWG parse as the hostname and port (ruling 8: never a second
  parser's reading of the URL), or None when it does not parse. The result is ASCII with httpx's own path and query
  escapes already applied, so httpx sends it unchanged."""
  try:
    pathname = url_pathname(raw_url)
    search = url_search(raw_url)
  except ValueError:  # not a special URL: only https reaches here past the guard
    return None
  if pathname is None or search is None:
    return None
  return pathname + search


async def pinned_https_fetch(raw_url: str, init: PinnedFetchInit, deps: PinnedFetchDeps | None = None) -> PinnedFetchResult:
  deps = deps or PinnedFetchDeps()
  validate_url = deps.validate_url or url_guard.validate_webhook_url

  if url_protocol(raw_url) is None:
    return PinnedUnsafeUrl(reason="invalid_url", detail="URL did not parse.")

  validation = await validate_url(raw_url)
  if not validation.ok:
    return PinnedUnsafeUrl(reason=validation.reason, detail=validation.detail)

  # The first vetted address: the guard rejects the whole set when ANY entry is unsafe, so the first is safe by
  # construction, and a deterministic choice keeps log output stable across retries.
  pinned_address = validation.resolved_addresses[0] if validation.resolved_addresses else None
  if not pinned_address:
    return PinnedTransportError(detail="No resolved address from validateWebhookUrl", pinned_address=None)

  path_and_search = _path_and_search(raw_url)
  if path_and_search is None:
    return PinnedUnsafeUrl(reason="invalid_url", detail="URL did not parse.")

  hostname = url_hostname(raw_url) or ""
  port = _port_of(raw_url)
  # RFC 7230 5.4: the port is left out of Host when it is the scheme default.
  host_header = hostname if port == 443 else f"{hostname}:{port}"
  ip_host = f"[{pinned_address}]" if ":" in pinned_address else pinned_address
  timeout_s = init.timeout_ms / 1000

  request = httpx.Request(
    init.method,
    f"https://{ip_host}:{port}{path_and_search}",
    headers={**init.headers, "host": host_header},
    content=init.body.encode("utf-8") if init.body else None,
    extensions={
      # SNI (and so certificate verification) on the original hostname, not the IP.
      "sni_hostname": hostname.strip("[]"),
      "timeout": {"connect": timeout_s, "read": timeout_s, "write": timeout_s, "pool": timeout_s},
    },
  )

  transport = deps.transport or httpx.AsyncHTTPTransport(retries=0)
  owns_transport = deps.transport is None
  try:
    async with asyncio.timeout(timeout_s):
      return await _send(transport, request, init, pinned_address)
  except TimeoutError:
    return PinnedTimeout(detail=f"Request exceeded {init.timeout_ms} ms wall-clock", pinned_address=pinned_address)
  except httpx.TimeoutException:
    return PinnedTimeout(detail=f"Socket idle for {init.timeout_ms} ms", pinned_address=pinned_address)
  except (httpx.HTTPError, OSError) as e:
    return PinnedTransportError(detail=str(e) or type(e).__name__, pinned_address=pinned_address)
  finally:
    if owns_transport:
      await transport.aclose()


# Node's IncomingMessage keeps only the first value of these headers when a response repeats them
# (lib/_http_incoming.js matchKnownFields / _addHeaderLine, joinDuplicateHeaders off).
_NODE_DROP_DUPLICATE_HEADERS = frozenset(
  {
    "age",
    "authorization",
    "content-length",
    "content-type",
    "etag",
    "expires",
    "from",
    "host",
    "if-modified-since",
    "if-unmodified-since",
    "last-modified",
    "location",
    "max-forwards",
    "proxy-authorization",
    "referer",
    "retry-after",
    "server",
    "user-agent",
  }
)


def node_response_headers(items: Iterable[tuple[str, str]]) -> dict[str, str]:
  """`res.headers` as Node builds it, then flattened as pinned-fetch.ts does (`v.join(', ')` for arrays).

  Repeated headers: the drop-duplicates set keeps the first value, `cookie` joins with '; ', `set-cookie` becomes an
  array (joined with ', ' by the TS), everything else joins with ', '. Keys are lowercased, in first-seen order.
  """
  headers: dict[str, str] = {}
  for name, value in items:
    key = name.lower()
    if key not in headers:
      headers[key] = value
    elif key in _NODE_DROP_DUPLICATE_HEADERS:
      continue
    elif key == "cookie":
      headers[key] = f"{headers[key]}; {value}"
    else:
      headers[key] = f"{headers[key]}, {value}"
  return headers


async def _send(transport: httpx.AsyncBaseTransport, request: httpx.Request, init: PinnedFetchInit, pinned_address: str) -> PinnedFetchResult:
  response = await transport.handle_async_request(request)
  try:
    status = response.status_code
    # Redirects are refused: following one would let a receiver bounce the dispatcher to a private address after the
    # SSRF guard cleared.
    if 300 <= status < 400:
      return PinnedRedirectBlocked(status=status, detail=f"Receiver returned {status}; redirects are refused.", pinned_address=pinned_address)

    chunks: list[bytes] = []
    total = 0
    truncated = False
    async for chunk in response.stream:  # type: ignore[union-attr]
      if total + len(chunk) > init.max_response_bytes:
        remaining = init.max_response_bytes - total
        if remaining > 0:
          chunks.append(chunk[:remaining])
        total = init.max_response_bytes
        truncated = True
        # No point pulling the rest over the wire.
        break
      chunks.append(chunk)
      total += len(chunk)

    return PinnedOk(
      status=status,
      headers=node_response_headers(response.headers.multi_items()),
      body=b"".join(chunks).decode("utf-8", errors="replace"),
      body_truncated=truncated,
      pinned_address=pinned_address,
    )
  finally:
    await response.aclose()
