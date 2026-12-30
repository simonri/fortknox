"""Billo (src/lib/digital-mailboxes/billo.ts): a stub until its part of channels.api.05 lands."""

from typing import Any

from api.common.port_stub import PortStub


def parse_billo_webhook(event_type: str | None, payload: str) -> dict[str, Any]:
  """parseBilloWebhook: `{eventType, documentId, enrollmentId, ...}` of a Billo callback; raises DigitalMailboxApiError when the
  body is not JSON."""
  raise PortStub("src/lib/digital-mailboxes/billo.ts:parseBilloWebhook")
