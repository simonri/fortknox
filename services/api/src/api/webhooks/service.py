"""Webhook URL safety guard (port of src/lib/webhooks/url-guard.ts, ported early by events.api.01).

SSRF mitigation: a webhook receiver URL is supplied by the caller, and the dispatcher POSTs HMAC-signed payloads to
it from the server's network position. Without validation a caller could aim the dispatcher at cloud metadata
(169.254.169.254), cluster-internal services, loopback and so on.

Two layers: the v1 create/update routes reject an unsafe URL with VALIDATION_ERROR, and the dispatcher re-checks it
before every request (DNS can change in between). Errors carry a stable `reason` so the route can surface it and the
dispatcher can stamp it on the delivery.
"""

import asyncio
import ipaddress
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

import dns.asyncresolver
import dns.exception
import dns.name
import dns.resolver

from api.common.whatwg_url import url_hostname, url_protocol

type WebhookUrlValidationReason = Literal[
  "invalid_url",
  "non_https_scheme",
  "dns_lookup_failed",
  "no_dns_records",
  "private_address",
  "loopback_address",
  "link_local_address",
  "cgnat_address",
  "metadata_address",
]


@dataclass(frozen=True, slots=True)
class WebhookUrlValidationError:
  reason: WebhookUrlValidationReason
  detail: str
  ok: Literal[False] = False


@dataclass(frozen=True, slots=True)
class WebhookUrlValidationOk:
  hostname: str
  resolved_addresses: list[str]
  """All A/AAAA records resolved at validation time. Every entry is publicly routable."""
  ok: Literal[True] = True


type WebhookUrlValidationResult = WebhookUrlValidationOk | WebhookUrlValidationError

type DnsResolver = Callable[[str], Awaitable[list[str]]]
"""`dns.resolve4` / `dns.resolve6`: the hostname's records, or an error with `.code` ('ENODATA', 'ENOTFOUND', ...)."""


@dataclass(frozen=True, slots=True)
class DnsResolvers:
  resolve4: DnsResolver | None = None
  resolve6: DnsResolver | None = None


class DnsResolveError(OSError):
  """A resolver failure carrying Node's dns error `code`."""

  def __init__(self, message: str, code: str) -> None:
    super().__init__(message)
    self.code = code


# dnspython's answers, mapped onto the codes Node's c-ares resolve4/resolve6 give (DECISIONS 2026-11-15, events.api.01,
# second round). Like c-ares `ares_query`, dns.asyncresolver only asks the nameservers in resolv.conf: never /etc/hosts,
# nss-myhostname, mDNS or the resolv.conf search domains (search=False).
_NO_RECORDS: tuple[tuple[type[BaseException], str], ...] = (
  (dns.resolver.NXDOMAIN, "ENOTFOUND"),
  (dns.resolver.NoAnswer, "ENODATA"),
  (dns.resolver.NoNameservers, "ESERVFAIL"),
  (dns.exception.Timeout, "ETIMEOUT"),
  (dns.name.EmptyLabel, "EBADNAME"),
  (dns.name.LabelTooLong, "EBADNAME"),
  (dns.name.NameTooLong, "EBADNAME"),
)


def _literal_code(hostname: str) -> str | None:
  """The code Node's c-ares `dns.resolve4`/`resolve6` answer an IP literal with: they never read a literal as an
  address. A dotted quad is looked up as a name and not found (ENOTFOUND); an IPv6 literal, bracketed as
  `URL.hostname` gives it or bare, is not a valid name (EBADNAME, a hard failure). It is answered here, before any
  query."""
  if hostname.startswith("[") and hostname.endswith("]"):
    return "EBADNAME"
  try:
    address = ipaddress.ip_address(hostname.split("%", 1)[0])
  except ValueError:
    return None
  return "ENOTFOUND" if address.version == 4 else "EBADNAME"


def _dns_resolver() -> dns.asyncresolver.Resolver:
  """The stub resolver over the system's resolv.conf nameservers (the seam tests point at a local nameserver)."""
  return dns.asyncresolver.Resolver()


def _error_code(error: BaseException) -> str:
  for kind, code in _NO_RECORDS:
    if isinstance(error, kind):
      return code
  return "ESERVFAIL"


async def _query(hostname: str, rdtype: Literal["A", "AAAA"], syscall: str) -> list[str]:
  literal = _literal_code(hostname)
  if literal is not None:
    raise DnsResolveError(f"{syscall} {literal} {hostname}", literal)
  try:
    answer = await _dns_resolver().resolve(hostname, rdtype, search=False)
  except Exception as e:
    code = _error_code(e)
    raise DnsResolveError(f"{syscall} {code} {hostname}", code) from e
  return [rdata.to_text() for rdata in answer]


async def _resolve4(hostname: str) -> list[str]:
  return await _query(hostname, "A", "queryA")


async def _resolve6(hostname: str) -> list[str]:
  return await _query(hostname, "AAAA", "queryAaaa")


async def _settle(resolver: DnsResolver, hostname: str) -> list[str] | BaseException:
  try:
    return await resolver(hostname)
  except Exception as e:
    return e


async def validate_webhook_url(raw_url: str, opts: DnsResolvers | None = None) -> WebhookUrlValidationResult:
  """The URL must be https and EVERY A/AAAA record of its hostname publicly routable.

  Resolving all records and rejecting if ANY is unsafe closes the round-robin bypass (a host with [public, private]
  records answering either per call). The rebinding window between this check and the request is closed by the
  pinned transport (api.webhooks.pinned_fetch)."""
  protocol = url_protocol(raw_url)
  if protocol is None:
    return WebhookUrlValidationError("invalid_url", "URL did not parse.")

  if protocol != "https:":
    return WebhookUrlValidationError("non_https_scheme", f"webhook_url must use https:// (got {protocol}).")

  hostname = url_hostname(raw_url) or ""
  resolve4 = (opts.resolve4 if opts else None) or _resolve4
  resolve6 = (opts.resolve6 if opts else None) or _resolve6

  # A and AAAA in parallel. ENODATA / ENOTFOUND for one family is normal (a v4-only or v6-only host); other errors
  # (server failure, timeout) are a hard failure when nothing resolved.
  results = await asyncio.gather(_settle(resolve4, hostname), _settle(resolve6, hostname))

  addresses: list[str] = []
  hard_failure: BaseException | None = None
  for result in results:
    if isinstance(result, list):
      addresses.extend(result)
    else:
      code = getattr(result, "code", None)
      if code not in ("ENODATA", "ENOTFOUND"):
        hard_failure = result

  if not addresses:
    if hard_failure is not None:
      return WebhookUrlValidationError("dns_lookup_failed", f"DNS lookup failed for {hostname}: {hard_failure}")
    return WebhookUrlValidationError("no_dns_records", f"No A/AAAA records for {hostname}.")

  for address in addresses:
    classification = classify_address(address)
    if classification != "public":
      return WebhookUrlValidationError(
        classification,
        f"Resolved address {address} for {hostname} is not publicly routable ({classification}).",
      )

  return WebhookUrlValidationOk(hostname=hostname, resolved_addresses=addresses)


type AddressClass = Literal["public", "loopback_address", "private_address", "link_local_address", "cgnat_address", "metadata_address"]

# The TS regexes have no u flag: \d is [0-9].
_V4 = re.compile(r"([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})")
_MAPPED = re.compile(r"::ffff:([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3})")


def classify_address(address: str) -> AddressClass:
  """The safety class of an IPv4 or IPv6 address string: 'public' only outside every unsafe range checked."""
  v4 = _V4.fullmatch(address)
  if v4:
    o = [int(v4.group(i)) for i in range(1, 5)]
    # Cloud metadata endpoint, before the broader 169.254.0.0/16 link-local check.
    if o[0] == 169 and o[1] == 254 and o[2] == 169 and o[3] == 254:
      return "metadata_address"
    if o[0] == 169 and o[1] == 254:
      return "link_local_address"
    if o[0] == 127:
      return "loopback_address"
    if o[0] == 10:
      return "private_address"
    if o[0] == 172 and 16 <= o[1] <= 31:
      return "private_address"
    if o[0] == 192 and o[1] == 168:
      return "private_address"
    if o[0] == 100 and 64 <= o[1] <= 127:
      return "cgnat_address"
    # 0.0.0.0/8: "this network", treated as loopback-equivalent.
    if o[0] == 0:
      return "loopback_address"
    return "public"

  # IPv6: minimal classification, case-insensitive.
  v6 = address.lower()
  if v6 in ("::1", "0:0:0:0:0:0:0:1"):
    return "loopback_address"
  if v6 in ("::", "0:0:0:0:0:0:0:0"):
    return "loopback_address"
  # ::ffff:0:0/96: IPv4-mapped IPv6, classified by the embedded IPv4.
  mapped = _MAPPED.fullmatch(v6)
  if mapped:
    return classify_address(mapped.group(1))
  # fc00::/7: unique local
  if re.match(r"f[cd]", v6):
    return "private_address"
  # fe80::/10: link-local
  if re.match(r"fe[89ab]", v6):
    return "link_local_address"
  return "public"
