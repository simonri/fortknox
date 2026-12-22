"""Fetch one vendor's icon from the vendor's own website (port of src/lib/vendor-logos/fetch.ts). Worker only.

Called by the cron once per domain, never per company and never from a browser. Every request is guarded:

- https only, port 443 only, no credentials in the URL, no IP literal;
- every A/AAAA record of the host must be public: not private, loopback, link-local, CGNAT or cloud metadata
  (api.webhooks.service.validate_webhook_url, the one definition of a safe address, shared with api.common.safe_fetch);
- at most three redirects, each hop checked again like the first;
- robots.txt honoured for our product token or `*` on every path we fetch (RFC 9309: a 4xx robots.txt allows all, an
  unreachable one allows nothing and the domain is retried later);
- 8 s per DNS check and per request, never past the domain's 45 s budget, the home page read up to 500 KB (icons live in
  its head), an icon refused above 300 KB, and only an image content type.

The remaining DNS-rebinding window between the check and the connect is the one safe_fetch documents; acceptable for a
read-only GET of a public icon whose bytes we only ever hand to our own image pipeline.

Icons are tried in this order: the largest apple-touch-icon of at least 96 px, an SVG icon (rasterised), the largest PNG
or ICO icon of at least 96 px, then /apple-touch-icon.png at the site root. Whatever is found is normalised to a 128 px
PNG (image.py); nothing is stored here.
"""

import asyncio
import ipaddress
import math
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal

import anyio
import httpx

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.content_disposition import decode_uri_component
from api.common.fetch import FetchInit
from api.common.js_error import error_name
from api.common.js_json import js_to_number
from api.common.whatwg_url import url_hostname, url_href, url_origin, url_pathname, url_protocol, url_search
from api.common.zod import js_trim
from api.mailer.standard_webhook import node_base64_decode
from api.parties.vendor_logos.excluded import is_excluded_domain
from api.parties.vendor_logos.html import IconLink, icon_links, resolve_url
from api.parties.vendor_logos.image import MIN_SOURCE_SIZE, NormalisedIcon, normalise_icon
from api.parties.vendor_logos.robots import ALLOW_ALL, RobotsRules, parse_robots, robots_allows
from api.settings import settings
from api.webhooks import service as webhooks_service
from api.webhooks.service import WebhookUrlValidationResult

USER_AGENT = f"FortknoxLogoFetcher/1.0 (+{settings.FRONTEND_BASE_URL})"
REQUEST_TIMEOUT_MS = 8_000
MAX_HTML_BYTES = 500 * 1024
MAX_ICON_BYTES = 300 * 1024
MAX_REDIRECTS = 3
# A whole domain, every request together, never takes longer than this.
DOMAIN_BUDGET_MS = 45_000

type IconSource = Literal["apple-touch-icon", "svg-icon", "icon", "root-apple-touch-icon"]


@dataclass(frozen=True, slots=True)
class FetchOutcome:
  """`retry` is something that may pass on a later try: a timeout, a 5xx, an unreachable robots.txt."""

  status: Literal["found", "missing", "blocked", "excluded", "retry"]
  reason: str | None = None
  icon: NormalisedIcon | None = None
  source: IconSource | None = None


type FetchImpl = Callable[[str, FetchInit], Awaitable[httpx.Response]]
type ValidateUrl = Callable[[str], Awaitable[WebhookUrlValidationResult]]


@dataclass(frozen=True, slots=True)
class FetchDeps:
  fetch_impl: FetchImpl | None = None
  validate_url: ValidateUrl | None = None
  timeout_ms: float = REQUEST_TIMEOUT_MS
  now: Callable[[], float] | None = None


type RefusedReason = Literal["unsafe_address", "not_https", "bad_port", "too_many_redirects", "robots", "bad_redirect"]
type FailedReason = Literal["timeout", "network", "dns", "no_dns", "robots_unreachable", "budget"]
type Overflow = Literal["truncate", "refuse"]


@dataclass(frozen=True, slots=True)
class _Reply:
  status: int
  url: str
  content_type: str = ""
  body: bytes | None = None


@dataclass(frozen=True, slots=True)
class _Refused:
  reason: RefusedReason


@dataclass(frozen=True, slots=True)
class _Failed:
  reason: FailedReason


type _GetResult = _Reply | _Refused | _Failed

_REDIRECT = frozenset({301, 302, 303, 307, 308})
_DATA_URL = re.compile(r"data:([^,;]*)((?:;[^,;]*)*?),(.*)", re.IGNORECASE | re.DOTALL | re.ASCII)


async def _cancel(res: httpx.Response) -> None:
  try:
    await res.aclose()
  except Exception:
    # The response is being dropped either way.
    pass


async def read_capped(res: httpx.Response, maximum: int, overflow: Overflow) -> bytes | None:
  """The body up to `maximum` bytes: truncated, or None when over the cap and `overflow` is refuse."""
  declared = js_to_number(res.headers.get("content-length") or "")
  if overflow == "refuse" and math.isfinite(declared) and declared > maximum:
    await _cancel(res)
    return None
  body = bytearray()
  async for chunk in res.aiter_bytes():
    body += chunk
    if len(body) > maximum:
      await _cancel(res)
      return bytes(body[:maximum]) if overflow == "truncate" else None
  return bytes(body)


def _failure_reason(err: Exception) -> FailedReason:
  return "timeout" if error_name(err) in ("TimeoutError", "AbortError") else "network"


def _refused_url(url: str) -> RefusedReason | None:
  """Why a serialized absolute URL is never requested, whatever it resolves to."""
  protocol = url_protocol(url)
  if protocol is None:
    return "bad_redirect"
  if protocol != "https:":
    return "not_https"
  authority = url.partition("://")[2].partition("/")[0]
  userinfo, _, host = authority.rpartition("@")
  if re.search(r":[0-9]+$", host):
    return "bad_port"
  if userinfo:
    return "unsafe_address"
  hostname = (url_hostname(url) or "").strip("[]")
  try:
    ipaddress.ip_address(hostname)
  except ValueError:
    return None if "." in hostname else "unsafe_address"
  return "unsafe_address"


class _Session:
  """One domain's fetching: its robots.txt per origin, its time budget, its guarded GETs."""

  def __init__(self, deps: FetchDeps) -> None:
    self._fetch = deps.fetch_impl or fetch_module.fetch
    self._validate_url = deps.validate_url or webhooks_service.validate_webhook_url
    self._timeout_ms = deps.timeout_ms
    self._now = deps.now or (lambda: time.monotonic() * 1000)
    self._deadline = self._now() + DOMAIN_BUDGET_MS
    self._robots: dict[str, RobotsRules | _Refused | _Failed] = {}

  async def _robots_for(self, origin: str) -> RobotsRules | _Refused | _Failed:
    if origin not in self._robots:
      self._robots[origin] = await self._read_robots(origin)
    return self._robots[origin]

  async def _read_robots(self, origin: str) -> RobotsRules | _Refused | _Failed:
    res = await self.get(f"{origin}/robots.txt", accept="text/plain,*/*;q=0.1", max_bytes=MAX_HTML_BYTES, overflow="truncate", robots=False)
    # A robots.txt behind a redirect we will not follow (to http, a loop) is unavailable: RFC 9309 allows all.
    if isinstance(res, _Refused):
      return res if res.reason == "unsafe_address" else ALLOW_ALL
    if isinstance(res, _Failed):
      return res if res.reason == "no_dns" else _Failed("robots_unreachable")
    if 200 <= res.status < 300:
      return parse_robots((res.body or b"").decode("utf-8", "replace"))
    return ALLOW_ALL if 400 <= res.status < 500 and res.status != 429 else _Failed("robots_unreachable")

  def _wait_ms(self) -> float:
    """How long the next wait may last: one request's timeout, never past the domain's budget."""
    return min(self._timeout_ms, self._deadline - self._now())

  async def _check_address(self, url: str) -> _Refused | _Failed | None:
    wait_ms = self._wait_ms()
    if wait_ms <= 0:
      return _Failed("budget")
    try:
      check = await asyncio.wait_for(self._validate_url(url), wait_ms / 1000)
    except TimeoutError:
      return _Failed("dns")
    if check.ok:
      return None
    if check.reason == "no_dns_records":
      return _Failed("no_dns")
    if check.reason == "dns_lookup_failed":
      return _Failed("dns")
    return _Refused("not_https" if check.reason in ("invalid_url", "non_https_scheme") else "unsafe_address")

  async def get(self, raw_url: str, *, accept: str, max_bytes: int, overflow: Overflow, robots: bool) -> _GetResult:
    """One guarded GET. `overflow` truncate keeps the first max_bytes (a page's head), refuse answers a body over the cap
    as None (an icon). `robots` checks robots.txt before each hop (False for robots.txt itself)."""
    url = raw_url
    for _hop in range(MAX_REDIRECTS + 1):
      if self._now() > self._deadline:
        return _Failed("budget")
      # The serialized form is what the check reads and what is requested: httpx and WHATWG agree on it.
      if url_protocol(url) == "https:":
        url = url_href(url) or url
      refused = _refused_url(url)
      if refused:
        return _Refused(refused)

      if robots:
        rules = await self._robots_for(url_origin(url) or "")
        if not isinstance(rules, RobotsRules):
          return rules
        if not robots_allows(rules, f"{url_pathname(url)}{url_search(url)}"):
          return _Refused("robots")

      # The DNS check and the request each wait at most what is left of the domain's budget, so one slow host never
      # outlives the cron's run.
      unsafe = await self._check_address(url)
      if unsafe:
        return unsafe
      wait_ms = self._wait_ms()
      if wait_ms <= 0:
        return _Failed("budget")
      try:
        res = await self._fetch(
          url,
          {"method": "GET", "redirect": "manual", "headers": {"user-agent": USER_AGENT, "accept": accept}, "signal": AbortSignal.timeout(wait_ms)},
        )
      except Exception as err:
        return _Failed(_failure_reason(err))

      if res.status_code in _REDIRECT:
        location = res.headers.get("location")
        await _cancel(res)
        if not location:
          return _Reply(res.status_code, url)
        target = resolve_url(location, url)
        if target is None:
          return _Refused("bad_redirect")
        url = target
        continue

      content_type = (res.headers.get("content-type") or "").lower()
      if not 200 <= res.status_code < 300:
        await _cancel(res)
        return _Reply(res.status_code, url, content_type)
      try:
        return _Reply(res.status_code, url, content_type, await read_capped(res, max_bytes, overflow))
      except Exception as err:
        await _cancel(res)
        return _Failed(_failure_reason(err))
    return _Refused("too_many_redirects")


def decode_data_url(url: str) -> bytes | None:
  """The bytes of a data: URL icon, when it is an image and within the icon cap."""
  m = _DATA_URL.fullmatch(url)
  if not m or not js_trim(m[1]).lower().startswith("image/"):
    return None
  payload = m[3]
  if len(payload) > MAX_ICON_BYTES * 2:
    return None
  try:
    data = node_base64_decode(payload) if ";base64" in m[2].lower() else decode_uri_component(payload).encode("utf-8", "replace")
  except ValueError:
    return None
  return data if len(data) <= MAX_ICON_BYTES else None


def _largest(links: Sequence[IconLink], kind: str, unknown_as: int) -> list[IconLink]:
  """The two largest icons of a kind that are big enough, or whose size the page does not state."""
  big_enough = [link for link in links if link.kind == kind and (link.declared_size is None or link.declared_size >= MIN_SOURCE_SIZE)]
  return sorted(big_enough, key=lambda link: -(unknown_as if link.declared_size is None else link.declared_size))[:2]


def icon_candidates(links: Sequence[IconLink], root: str) -> list[tuple[str, IconSource]]:
  """The icon candidates, (url, source), in the order they are tried."""
  # An apple-touch-icon without sizes is almost always 180 px.
  candidates: list[tuple[str, IconSource]] = [
    *((link.url, "apple-touch-icon") for link in _largest(links, "apple-touch-icon", 180)),
    *((link.url, "svg-icon") for link in [link for link in links if link.kind == "svg-icon"][:1]),
    *((link.url, "icon") for link in _largest(links, "icon", 0)),
    (f"{url_origin(root)}/apple-touch-icon.png", "root-apple-touch-icon"),
  ]
  first: dict[str, IconSource] = {}
  for url, source in candidates:
    first.setdefault(url, source)
  return list(first.items())


async def fetch_vendor_icon(domain: str, deps: FetchDeps | None = None) -> FetchOutcome:
  """Fetch, check and normalise one domain's icon. Never raises for anything the network does."""
  if is_excluded_domain(domain):
    return FetchOutcome("excluded")
  session = _Session(deps or FetchDeps())
  transient: str | None = None
  blocked: str | None = None

  root = f"https://{domain}/"
  home = await session.get(root, accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.1", max_bytes=MAX_HTML_BYTES, overflow="truncate", robots=True)
  links: list[IconLink] = []
  if isinstance(home, _Refused):
    # An unsafe address is a refusal of the domain; a redirect to http or a loop only means no page to read.
    if home.reason == "unsafe_address":
      return FetchOutcome("blocked", home.reason)
    if home.reason == "robots":
      blocked = "robots"
  elif isinstance(home, _Failed):
    if home.reason == "no_dns":
      return FetchOutcome("missing", "no_dns")
    transient = home.reason
  elif home.status in (401, 403, 451):
    return FetchOutcome("blocked", f"http_{home.status}")
  elif home.status == 429 or home.status >= 500:
    transient = f"http_{home.status}"
  else:
    root = home.url
    if home.body and re.search("html|xml", home.content_type or "text/html"):
      links = icon_links(home.body.decode("utf-8", "replace"), home.url)

  for url, source in icon_candidates(links, root):
    if url.startswith("data:"):
      data = decode_data_url(url)
    else:
      res = await session.get(url, accept="image/*", max_bytes=MAX_ICON_BYTES, overflow="refuse", robots=True)
      if isinstance(res, _Refused):
        if res.reason == "robots":
          blocked = blocked or "robots"
        continue
      if isinstance(res, _Failed):
        transient = transient or res.reason
        continue
      if res.status == 429 or res.status >= 500:
        transient = transient or f"http_{res.status}"
      data = res.body if res.content_type.startswith("image/") else None
    if not data:
      continue
    icon = await anyio.to_thread.run_sync(normalise_icon, data)
    if isinstance(icon, NormalisedIcon):
      return FetchOutcome("found", icon=icon, source=source)

  if blocked:
    return FetchOutcome("blocked", blocked)
  if transient:
    return FetchOutcome("retry", transient)
  return FetchOutcome("missing", "no_usable_icon" if links else "no_icon_links")
