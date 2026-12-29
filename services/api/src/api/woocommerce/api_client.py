"""Minimal WooCommerce REST API (wc/v3) client for the order feed (port of
src/extensions/general/woocommerce/lib/api-client.ts).

Auth is HTTP Basic (consumer key as username, secret as password) over HTTPS only. Some hosts (Apache CGI, security plugins)
strip the Authorization header, so WooCommerce sees an anonymous request and answers 401 (or 403 woocommerce_rest_cannot_view);
that is retried once with the documented query-string credential fallback, and the credentials object remembers the mode for the
rest of the run. The fallback is why plain-http stores are refused outright (keys in a cleartext URL are a credentials leak).

Every request carries an identifying User-Agent: WAFs and security plugins (Cloudflare, Wordfence, mod_security) answer
header-less server traffic with an HTML 403 before WooCommerce ever runs (crm#1669). Such a refusal is tagged
STORE_FIREWALL_CODE so the connect routes can tell the merchant what to allow, and so the nightly sync never mistakes it for a
revoked key.

The store URL is tenant input that the server connects to, so every request re-normalises the stored URL and goes through
`safe_fetch`: public addresses only, checked at request time, and no redirects followed.

Typical WooCommerce hosts are slow shared PHP boxes: requests run sequentially, pages are capped at 100 rows, and 429/5xx
responses get a short exponential backoff before the error is surfaced.
"""

import base64
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote_plus

import httpx

from api.common import utils
from api.common.abort import AbortSignal
from api.common.js_error import error_message, js_slice
from api.common.js_json import json_parse
from api.common.js_regex import js_re
from api.common.safe_fetch import is_unsafe_url_error, read_body_with_cap, safe_fetch
from api.common.whatwg_url import url_hostname, url_href, url_origin, url_pathname, url_protocol
from api.common.zod import js_trim
from api.companies.branding_config import get_branding
from api.woocommerce.types import WooOrder, WooRefund

_REQUEST_TIMEOUT_MS = 30_000
_ERROR_BODY_CAP_BYTES = 64 * 1024
"""Error bodies are read for diagnosis only; a WAF page is never this big."""
_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
_RETRY_DELAYS_MS = (1_000, 3_000)
WC_PAGE_SIZE = 100
"""wc/v3 hard maximum for per_page."""
_MAX_REFUND_PAGES = 10
"""Hard cap on refund pages per order; a real order never approaches this."""

STORE_FIREWALL_CODE = "accounted_store_firewall"
"""Something in front of WooCommerce (WAF, security plugin, host protection) refused the request."""
INVALID_STORE_URL_CODE = "accounted_invalid_store_url"
"""The stored store URL fails re-normalisation."""
UNSAFE_STORE_URL_CODE = "accounted_unsafe_store_url"
"""The SSRF guard refused to connect."""


def woo_user_agent() -> str:
  """Sent on every request to the store. Named so a merchant can find (and allow) us in their firewall log; a missing
  User-Agent is a classic bot signal that WAFs block outright."""
  return f"Fortknox-WooCommerce/1.0 (+{get_branding().app_url})"


@dataclass(slots=True)
class WooCredentials:
  store_url: str
  consumer_key: str
  consumer_secret: str
  auth_mode: Literal["header", "query"] | None = None
  """How the store accepted the keys last time. None or 'header' means "try the Authorization header first"; wc_get records
  'query' once the query-string fallback has worked, so the rest of a run (every order page and refund list share one object)
  skips the request known to fail. Never persisted."""


@dataclass(frozen=True, slots=True)
class WooStoreInfo:
  """Store metadata read at connect time."""

  name: str | None
  """WordPress site title from GET {store}/wp-json/ (public, unauthenticated)."""
  currency: str | None
  """ISO 4217 store currency, when readable."""
  prices_include_tax: bool | None
  wc_version: str | None


class WooCommerceApiError(Exception):
  """`status` is the HTTP status, or 0 for network-level failures; `woo_code` the WooCommerce error code, if any.
  `diagnostics` (WooErrorDiagnostics: bodyKind, server, cfRay, cfMitigated, htmlTitle, guardReason, queryAuth) says what
  the error response looked like; never the credentials or the request URL (which holds the keys in query-string mode)."""

  def __init__(self, message: str, status: int, woo_code: str | None = None, diagnostics: dict[str, Any] | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.status = status
    self.woo_code = woo_code
    self.diagnostics = diagnostics or {}


def is_revoked_credentials_error(error: object) -> bool:
  """Whether an API error means the credentials themselves are dead (key deleted or demoted in wp-admin), as opposed to a
  transient failure. Used to flip a connection to status 'revoked' so the UI offers a reconnect instead of the cron retrying
  forever. A firewall refusal is not that: the keys never reached WooCommerce, and wiping them would force a reconnect that the
  same firewall blocks again."""
  return isinstance(error, WooCommerceApiError) and error.woo_code != STORE_FIREWALL_CODE and error.status in (401, 403)


# ── The store URL ────────────────────────────────────────────────────────────────────────────────────────────────────

_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://")
_IPV4 = re.compile(r"([0-9]{1,3})\.([0-9]{1,3})\.[0-9]{1,3}\.[0-9]{1,3}")


def _is_disallowed_host(hostname: str) -> bool:
  """Hostnames the server must never fetch: the store URL is user input that we probe server-side, so
  loopback/link-local/private ranges and internal naming conventions are refused outright (SSRF guard). Hostname-level only; a
  public DNS name resolving to a private address is caught later by `safe_fetch`."""
  h = hostname.lower()
  if h == "localhost" or h.endswith((".localhost", ".local", ".internal")):
    return True
  # IPv6 literals: never a real store.
  if ":" in h:
    return True
  v4 = _IPV4.fullmatch(h)
  if v4 is None:
    return False
  a, b = int(v4[1]), int(v4[2])
  return a in (0, 10, 127) or (a == 169 and b == 254) or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)


def normalize_store_url(value: str) -> str | None:
  """Normalize and validate a user-entered store URL to an https origin plus optional subdirectory path (WordPress installs
  under a path are common), lowercased host, no trailing slash, no query/fragment/credentials, and no private/internal hosts.
  None for anything invalid, including plain http."""
  trimmed = js_trim(value)
  if not trimmed:
    return None
  url = trimmed if _SCHEME.match(trimmed) else f"https://{trimmed}"
  if url_protocol(url) != "https:":
    return None
  origin, pathname = url_origin(url) or "", url_pathname(url) or ""
  # Anything besides the origin and the path is credentials, a query or a fragment (a bare trailing '#' is none).
  if (url_href(url) or "").removesuffix("#") != f"{origin}{pathname}":
    return None
  if _is_disallowed_host(url_hostname(url) or ""):
    return None
  return f"{origin}{pathname.rstrip('/')}"


def _store_origin_of(creds: WooCredentials) -> str:
  """Re-run the connect-time normalisation on the STORED store URL at use time: the value in the database is not trusted to
  still be an https public-host origin. A row that fails here is refused with a clear, non-retryable error instead of
  fetched."""
  normalized = normalize_store_url(creds.store_url)
  if not normalized:
    raise WooCommerceApiError(f"WooCommerce store URL is not a valid https store address ({creds.store_url}); reconnect the store", 0, INVALID_STORE_URL_CODE)
  return normalized


# ── Requests ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def _form_encode(value: str) -> str:
  """As URLSearchParams serialises."""
  return quote_plus(value, safe="*").replace("~", "%7E")


def _build_url(creds: WooCredentials, path: str, params: Mapping[str, str], credentials_in_query: bool) -> str:
  query = dict(params)
  if credentials_in_query:
    query |= {"consumer_key": creds.consumer_key, "consumer_secret": creds.consumer_secret}
  search = "&".join(f"{_form_encode(key)}={_form_encode(value)}" for key, value in query.items())
  return f"{_store_origin_of(creds)}/wp-json/wc/v3{path}{f'?{search}' if search else ''}"


async def _guarded_get(url: str, headers: Mapping[str, str]) -> httpx.Response:
  """safe_fetch: public address only (checked now, not at connect time), no redirects. A 3xx from the store is a failure, never
  a hop."""
  return await safe_fetch(
    url,
    {
      "headers": {"Accept": "application/json", "User-Agent": woo_user_agent(), **headers},
      "signal": AbortSignal.timeout(_REQUEST_TIMEOUT_MS),
    },
  )


async def _request_once(creds: WooCredentials, path: str, params: Mapping[str, str], credentials_in_query: bool) -> httpx.Response:
  headers: dict[str, str] = {}
  if not credentials_in_query:
    headers["Authorization"] = f"Basic {base64.b64encode(f'{creds.consumer_key}:{creds.consumer_secret}'.encode()).decode()}"
  return await _guarded_get(_build_url(creds, path, params, credentials_in_query), headers)


def _as_terminal_guard_error(error: Exception) -> WooCommerceApiError | None:
  """Guard refusals (bad stored URL, private address, redirect) are terminal: retrying the same URL cannot succeed and must not
  spend the backoff budget."""
  if isinstance(error, WooCommerceApiError):
    return error
  if is_unsafe_url_error(error):
    return WooCommerceApiError(
      f"WooCommerce store refused by outbound URL guard: {getattr(error, 'detail', '')}",
      0,
      UNSAFE_STORE_URL_CODE,
      {"guardReason": getattr(error, "reason", None)},
    )
  return None


# ── Error answers ────────────────────────────────────────────────────────────────────────────────────────────────────

_FIREWALL_STATUS = frozenset({401, 403, 406})
"""Statuses a WAF or host protection answers with when it refuses a request."""
_HTML_START = re.compile(r"<(?:!doctype|html|head|body)", re.IGNORECASE)
_HTML_TITLE = re.compile(r"<title[^>]*>([^<]*)</title>", re.IGNORECASE)
_WHITESPACE = js_re(r"\s+")


def _html_title_of(text: str) -> str | None:
  match = _HTML_TITLE.search(text)
  title = js_trim(_WHITESPACE.sub(" ", match[1])) if match else ""
  return js_slice(title, 120) if title else None


async def _parse_error(response: httpx.Response, credentials_in_query: bool) -> WooCommerceApiError:
  try:
    body = await read_body_with_cap(response, _ERROR_BODY_CAP_BYTES)
    trimmed = js_trim(body.decode("utf-8", "replace")) if body else ""
  except Exception:
    # Unreadable body; the status and headers still say something.
    trimmed = ""

  woo_code: str | None = None
  detail = ""
  body_kind: Literal["json", "html", "text", "empty"] = "text" if trimmed else "empty"
  if trimmed.startswith("{"):
    try:
      parsed = json_parse(trimmed)
    except ValueError:
      pass  # Not JSON after all; classified below.
    else:
      body_kind = "json"
      woo_code = parsed["code"] if isinstance(parsed.get("code"), str) else None
      detail = parsed["message"] if isinstance(parsed.get("message"), str) else ""
  if body_kind != "json" and (_HTML_START.match(trimmed) or "html" in response.headers.get("content-type", "")):
    body_kind = "html"

  cf_mitigated = response.headers.get("cf-mitigated")
  diagnostics = {
    "bodyKind": body_kind,
    "server": response.headers.get("server"),
    "cfRay": response.headers.get("cf-ray"),
    "cfMitigated": cf_mitigated,
    "htmlTitle": _html_title_of(trimmed) if body_kind == "html" else None,
    "queryAuth": credentials_in_query,
  }

  # WooCommerce and WordPress always refuse with a JSON body carrying a code. A refusal without one was written by something in
  # front of them.
  if cf_mitigated or (response.status_code in _FIREWALL_STATUS and woo_code is None):
    woo_code = STORE_FIREWALL_CODE
    detail = detail or "refused before WooCommerce (firewall or host protection)"

  return WooCommerceApiError(f"WooCommerce API {response.status_code}{f': {detail}' if detail else ''}", response.status_code, woo_code, diagnostics)


def _is_header_auth_rejected(error: WooCommerceApiError) -> bool:
  """The anonymous-request answer of a host that dropped the Authorization header: WordPress answers 401 when no user is
  resolved, but some setups (a security plugin that sets a user, a proxy) turn it into a 403 with the same code. A firewall
  refusal never qualifies: retrying would only resend the keys, now in a URL, to the same wall."""
  if error.woo_code == STORE_FIREWALL_CODE:
    return False
  return error.status == 401 or (error.status == 403 and error.woo_code == "woocommerce_rest_cannot_view")


# ── The API ──────────────────────────────────────────────────────────────────────────────────────────────────────────


async def wc_get(creds: WooCredentials, path: str, params: Mapping[str, str] | None = None) -> Any:
  """GET a wc/v3 path. Retries the header-stripped-auth case (401, or 403 woocommerce_rest_cannot_view, with query-string
  credentials) once, and 429/5xx and network failures with a short backoff."""
  credentials_in_query = creds.auth_mode == "query"
  last_error: WooCommerceApiError | None = None
  for attempt in range(len(_RETRY_DELAYS_MS) + 1):
    may_retry = attempt < len(_RETRY_DELAYS_MS)
    try:
      response = await _request_once(creds, path, params or {}, credentials_in_query)
    except Exception as error:
      terminal = _as_terminal_guard_error(error)
      if terminal is not None:
        raise terminal from (None if terminal is error else error)
      # Network/timeout errors: retry on the same backoff schedule.
      last_error = WooCommerceApiError(f"WooCommerce request failed: {error_message(error)}", 0)
      if not may_retry:
        raise last_error from error
      await utils.sleep(_RETRY_DELAYS_MS[attempt])
      continue

    if response.is_success:
      creds.auth_mode = "query" if credentials_in_query else "header"
      return json_parse(await response.aread())

    last_error = await _parse_error(response, credentials_in_query)
    if not credentials_in_query and _is_header_auth_rejected(last_error):
      # Host may be stripping the Authorization header; the documented fallback is credentials in the query string.
      credentials_in_query = True
      continue
    if response.status_code in _RETRYABLE_STATUS and may_retry:
      await utils.sleep(_RETRY_DELAYS_MS[attempt])
      continue
    raise last_error
  raise last_error or WooCommerceApiError("WooCommerce request failed", 0)


async def list_orders_page(creds: WooCredentials, *, modified_after: str, page: int) -> list[WooOrder]:
  """One page of orders modified after the cursor (an ISO timestamp, read as UTC: dates_are_gmt is always sent),
  oldest-modified first so the caller's cursor advances chronologically. Requires WooCommerce 5.8+ (modified_after); older
  stores fail with a woocommerce_rest_invalid_param style error surfaced to the connection's error state."""
  return await wc_get(
    creds,
    "/orders",
    {
      "modified_after": modified_after,
      "dates_are_gmt": "true",
      "status": "any",
      "orderby": "modified",
      "order": "asc",
      "per_page": str(WC_PAGE_SIZE),
      "page": str(page),
    },
  )


async def list_order_refunds(creds: WooCredentials, order_id: int) -> list[WooRefund]:
  """All refunds of one order. Terminates on an EMPTY batch, not a short one (hosts may cap per_page below our request, same as
  the order pagination), dedupes by id so a host that ignores `page` cannot loop forever, and caps total pages as a final
  backstop."""
  refunds: list[WooRefund] = []
  seen: set[int] = set()
  for page in range(1, _MAX_REFUND_PAGES + 1):
    batch: list[WooRefund] = await wc_get(creds, f"/orders/{order_id}/refunds", {"per_page": str(WC_PAGE_SIZE), "page": str(page)})
    fresh = [refund for refund in batch if refund["id"] not in seen]
    if not fresh:
      return refunds
    seen.update(refund["id"] for refund in fresh)
    refunds.extend(fresh)
  # Cap exhausted with data still flowing: returning the partial list would let the sync advance its cursor past refunds it
  # never saw. Raising routes into the caller's refund-failure path instead (order held, cursor capped, retried next run).
  raise WooCommerceApiError(f"Refund pagination cap exceeded for order {order_id}", 0)


async def test_connection_and_fetch_store_info(creds: WooCredentials) -> WooStoreInfo:
  """Verify credentials and read store metadata. The one-order probe is the authoritative credential check (it exercises the
  read scope the feed needs); title and settings lookups are best-effort extras."""
  await wc_get(creds, "/orders", {"per_page": "1"})
  currency, prices_include_tax = await _general_settings(creds)
  wc_version = await _wc_version(creds)
  return WooStoreInfo(name=await _site_title(creds), currency=currency, prices_include_tax=prices_include_tax, wc_version=wc_version)


async def _general_settings(creds: WooCredentials) -> tuple[str | None, bool | None]:
  """The store's (currency, prices_include_tax). Settings need broader permissions on some setups; the feed works without."""
  currency: str | None = None
  prices_include_tax: bool | None = None
  try:
    settings = await wc_get(creds, "/settings/general")
    setting = next((s for s in settings if s.get("id") == "woocommerce_currency"), {}).get("value")
    if isinstance(setting, str) and setting:
      currency = setting.upper()
    setting = next((s for s in settings if s.get("id") == "woocommerce_prices_include_tax"), {}).get("value")
    if isinstance(setting, str):
      prices_include_tax = setting == "yes"
  except Exception:
    pass
  return currency, prices_include_tax


async def _wc_version(creds: WooCredentials) -> str | None:
  """system_status is admin-capability data and often blocked; optional."""
  try:
    status = await wc_get(creds, "/system_status")
    return (status.get("environment") or {}).get("version") or None
  except Exception:
    return None


async def _site_title(creds: WooCredentials) -> str | None:
  """The WP REST index is public and carries the site title. Cosmetic only."""
  try:
    response = await _guarded_get(f"{_store_origin_of(creds)}/wp-json/", {})
    if not response.is_success:
      await response.aclose()
      return None
    return json_parse(await response.aread()).get("name") or None
  except Exception:
    return None
