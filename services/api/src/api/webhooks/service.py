"""Webhook services. Stubs for the parts other modules need before events is ported (PLAN 4.10)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from api.common.port_stub import PortStub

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


async def validate_webhook_url(raw_url: str, opts: DnsResolvers | None = None) -> WebhookUrlValidationResult:
  """The URL must be https and EVERY A/AAAA record of its hostname publicly routable."""
  raise PortStub("src/lib/webhooks/url-guard.ts:validateWebhookUrl")
