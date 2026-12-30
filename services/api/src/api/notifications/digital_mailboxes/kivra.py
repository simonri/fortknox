"""Kivra (src/lib/digital-mailboxes/kivra.ts): stubs until channels.api.06 lands."""

from typing import Any

from api.common.port_stub import PortStub


def parse_kivra_webhook(payload: str) -> dict[str, Any] | None:
  """parseKivraWebhook: `{id, type, companyKey, contentKey, vatNumber}` of a Kivra Partner API event, None for an event type it does
  not act on; raises DigitalMailboxApiError when the body is not JSON."""
  raise PortStub("src/lib/digital-mailboxes/kivra.ts:parseKivraWebhook")


def verify_kivra_webhook_signature(*, secret: str, payload: str, timestamp: str | None, signatures: list[str], now_ms: float | None = None) -> bool:
  """verifyKivraWebhookSignature: X-KIVRA-SIGNATURE v1=<hex HMAC-SHA256 of "<t>:<raw body>">, any of the values, with a five-minute
  replay window."""
  raise PortStub("src/lib/digital-mailboxes/kivra.ts:verifyKivraWebhookSignature")
