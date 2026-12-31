"""Resend's outbound delivery webhook; port of src/extensions/general/email/lib/delivery-webhook.ts.

"Accepted by Resend" and "the recipient's server took it" are two different facts, and only the first is known when a
send returns. Resend reports the second later, naming the recipient(s) each event is about in `data.to`, so one message
can carry independent To/CC outcomes. This module verifies the signed payload and maps it onto the provider status stored
on the invoice delivery row.
"""

from datetime import UTC, datetime
from typing import Any

from api.common.js_error import error_message
from api.common.pdf.number_text import js_date_parse_ms
from api.common.shared_types import InvoiceDeliveryProviderStatus
from api.common.zod import js_length, js_trim
from api.mailer.delivery_reports import ProviderDeliveryReport
from api.settings import settings
from api.supplier_invoices.resend_inbound import resend_api_key, svix_verify


class ResendDeliverySignatureError(Exception):
  pass


# Events that say something about whether the message arrived. `email.sent` and `email.scheduled` only repeat what the
# send call already told us, and open/click tracking is not enabled: both are ignored on purpose.
_STATUS_BY_EVENT: dict[str, InvoiceDeliveryProviderStatus] = {
  "email.delivered": "delivered",
  "email.delivery_delayed": "delayed",
  "email.complained": "complained",
  "email.bounced": "bounced",
  "email.failed": "failed",
  "email.suppressed": "suppressed",
}


def is_delivery_webhook_configured() -> bool:
  return bool(settings.RESEND_DELIVERY_WEBHOOK_SECRET)


def verify_delivery_webhook(raw_body: str, headers: Any) -> dict[str, Any]:
  """Verify the Svix-signed payload with RESEND_DELIVERY_WEBHOOK_SECRET: a separate Resend endpoint from the inbound
  document mailbox, so it has its own signing secret."""
  secret = settings.RESEND_DELIVERY_WEBHOOK_SECRET
  if not secret:
    raise RuntimeError("RESEND_DELIVERY_WEBHOOK_SECRET is required")
  try:
    resend_api_key()  # The SDK client the TS verified with refuses a missing key.
    return svix_verify(raw_body, headers.get("svix-id") or "", headers.get("svix-timestamp") or "", headers.get("svix-signature") or "", secret)
  except Exception as err:
    raise ResendDeliverySignatureError(error_message(err) or "Invalid signature") from err


def _text(value: Any) -> str | None:
  return (js_trim(value) or None) if isinstance(value, str) else None


def _recipient_addresses(value: Any) -> list[str]:
  """The impacted addresses, trimmed and without repeats; at most 100."""
  if not isinstance(value, list):
    return []
  recipients: dict[str, str] = {}
  for item in value:
    address = _text(item)
    if address is None or js_length(address) > 320:
      continue
    recipients.setdefault(address.lower(), address)
    if len(recipients) == 100:
      break
  return list(recipients.values())


def _part(data: dict[str, Any], key: str) -> dict[str, Any]:
  value = data.get(key)
  return value if isinstance(value, dict) else {}


def _reason_text(event_type: str, data: dict[str, Any]) -> str | None:
  """Read defensively: a provider that ships a new event shape must degrade to "no reason given" rather than raise,
  which would turn every retry into another failed delivery report."""
  if event_type == "email.bounced":
    bounce = _part(data, "bounce")
    classification = "/".join(filter(None, [_text(bounce.get("type")), _text(bounce.get("subType"))]))
    return " ".join(filter(None, [_text(bounce.get("message")), classification])) or None
  if event_type == "email.failed":
    return _text(_part(data, "failed").get("reason"))
  if event_type == "email.suppressed":
    suppressed = _part(data, "suppressed")
    return " ".join(filter(None, [_text(suppressed.get("message")), _text(suppressed.get("type"))])) or None
  return None


def _iso(moment: datetime) -> str:
  return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> str:
  parsed = js_date_parse_ms(value) if isinstance(value, str) else None
  return _iso(datetime.now(UTC) if parsed is None else datetime.fromtimestamp(parsed / 1000, UTC))


def to_delivery_report(event: dict[str, Any]) -> ProviderDeliveryReport | None:
  """A verified event as a delivery report, or None when it says nothing about arrival. The provider clock wins over
  ingestion time: webhooks can be retried hours later, and the status timestamp must stay the moment the outcome
  happened."""
  event_type = event.get("type")
  status = _STATUS_BY_EVENT.get(event_type) if isinstance(event_type, str) else None
  if status is None:
    return None
  data = _part(event, "data")
  provider_message_id = _text(data.get("email_id"))
  if provider_message_id is None:
    return None
  return ProviderDeliveryReport(
    provider_message_id=provider_message_id,
    status=status,
    occurred_at=_parse_timestamp(event.get("created_at")),
    detail=_reason_text(str(event_type), data),
    recipients=_recipient_addresses(data.get("to")),
  )
