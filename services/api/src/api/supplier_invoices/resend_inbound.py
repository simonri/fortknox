"""The invoice inbox's Resend inbound adapter (port of src/extensions/general/invoice-inbox/lib/resend-inbound.ts,
ported early by purchasing.api.02 for POST /extensions/ext/invoice-inbox/inbound; PLAN 4.6 keeps the Resend inbound
format as one adapter).

Accounted used the `resend` SDK; here the same REST calls go over httpx (`resend_request`), each answering the SDK's
`{data, error}` pair, and the webhook's Svix signature is checked with hmac as svix's Webhook.verify does (no new
dependency). The recipient parsing (shared-domain addresses, +lev/+ver tags) is pure and ported verbatim.
"""

import base64
import hashlib
import hmac
import time
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from api.common.js_json import json_parse
from api.common.pdf.number_text import js_date_parse_ms
from api.common.zod import compile_js_regex, js_trim
from api.settings import settings

RESEND_API_BASE_URL = "https://api.resend.com"
_TIMEOUT = httpx.Timeout(30.0)
# svix's Webhook.verify: a message more than five minutes off the clock is refused.
_TOLERANCE_SECONDS = 5 * 60


@dataclass(frozen=True, slots=True)
class ResendResult:
  """The SDK's `{ data, error }`: `error` is `{ name, message, statusCode }` when the call failed."""

  data: Any = None
  error: dict[str, Any] | None = None


def _api_key() -> str:
  if not settings.RESEND_API_KEY:
    raise RuntimeError("RESEND_API_KEY is required")
  return settings.RESEND_API_KEY


async def resend_request(method: str, path: str, *, json: Any = None, params: dict[str, Any] | None = None) -> ResendResult:
  """One Resend REST call, as the SDK answered it: the parsed body on a 2xx, else `{ name, message, statusCode }`."""
  headers = {"Authorization": f"Bearer {_api_key()}", "User-Agent": "fortknox-invoice-inbox"}
  try:
    async with httpx.AsyncClient(base_url=RESEND_API_BASE_URL, timeout=_TIMEOUT) as client:
      response = await client.request(method, path, json=json, params=params, headers=headers)
  except httpx.HTTPError as e:
    return ResendResult(
      error={"name": "application_error", "message": str(e) or "Unable to fetch data. The request could not be resolved.", "statusCode": None}
    )
  try:
    body = response.json() if response.content else None
  except ValueError:
    body = None
  if response.is_success:
    return ResendResult(data=body)
  message = body.get("message") if isinstance(body, dict) else None
  name = body.get("name") if isinstance(body, dict) else None
  return ResendResult(error={"name": name or "application_error", "message": message or response.reason_phrase, "statusCode": response.status_code})


class ResendSignatureError(Exception):
  def __init__(self, message: str) -> None:
    super().__init__(message)
    self.message = message
    self.name = "ResendSignatureError"


def _svix_verify(payload: str, svix_id: str, svix_timestamp: str, svix_signature: str, secret: str) -> Any:
  """svix's Webhook.verify: the parsed payload, or a raised error naming what failed."""
  if not svix_id or not svix_timestamp or not svix_signature:
    raise ValueError("Missing required headers")
  try:
    timestamp = int(svix_timestamp)
  except ValueError as e:
    raise ValueError("Invalid Signature Headers") from e
  now = int(time.time())
  if timestamp < now - _TOLERANCE_SECONDS:
    raise ValueError("Message timestamp too old")
  if timestamp > now + _TOLERANCE_SECONDS:
    raise ValueError("Message timestamp too new")
  key = base64.b64decode(secret.removeprefix("whsec_"))
  expected = base64.b64encode(hmac.new(key, f"{svix_id}.{svix_timestamp}.{payload}".encode(), hashlib.sha256).digest()).decode()
  for versioned in svix_signature.split(" "):
    version, _, signature = versioned.partition(",")
    if version == "v1" and hmac.compare_digest(signature, expected):
      return json_parse(payload)
  raise ValueError("No matching signature found")


def verify_inbound_webhook(raw_body: str, headers: Any) -> Any:
  """Verify the Svix-signed webhook payload with RESEND_INBOUND_WEBHOOK_SECRET. ResendSignatureError on a bad
  signature, the parsed event on success."""
  secret = settings.RESEND_INBOUND_WEBHOOK_SECRET
  if not secret:
    raise RuntimeError("RESEND_INBOUND_WEBHOOK_SECRET is required")
  _api_key()  # The SDK client the TS built first refuses a missing key before any verification.
  try:
    return _svix_verify(raw_body, headers.get("svix-id") or "", headers.get("svix-timestamp") or "", headers.get("svix-signature") or "", secret)
  except Exception as err:
    raise ResendSignatureError(str(err) or "Invalid signature") from err


async def fetch_receiving_email(email_id: str, *, html_format: Literal["data_uri", "cid"] | None = None) -> dict[str, Any]:
  """The full received email (body, headers, attachment metadata) by email_id. By default Resend rewrites the HTML's
  cid: image references to data: URIs; html_format 'cid' keeps the references as received."""
  result = await resend_request("GET", f"/emails/receiving/{email_id}", params={"html_format": html_format} if html_format else None)
  if result.error is not None or not result.data:
    raise RuntimeError(f"Failed to fetch received email {email_id}: {(result.error or {}).get('message') or 'no data'}")
  return result.data


@dataclass(frozen=True, slots=True)
class ResendAttachmentDownload:
  id: str
  filename: str
  content_type: str
  buffer: bytes


async def fetch_inbound_attachment(email_id: str, attachment_id: str) -> ResendAttachmentDownload:
  """A single attachment's bytes via its short-lived download_url."""
  result = await resend_request("GET", f"/emails/receiving/{email_id}/attachments/{attachment_id}")
  if result.error is not None or not result.data:
    raise RuntimeError(f"Failed to fetch attachment {attachment_id}: {(result.error or {}).get('message') or 'no data'}")
  data = result.data
  async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True) as client:
    response = await client.get(data["download_url"])
  if not response.is_success:
    raise RuntimeError(f"Download URL returned {response.status_code} for attachment {attachment_id}")
  return ResendAttachmentDownload(
    id=data["id"], filename=data.get("filename") or f"attachment-{data['id']}", content_type=data.get("content_type"), buffer=response.content
  )


# ── Recipients ────────────────────────────────────────────────────────────────────────────────────────────────────

_ADDRESS = compile_js_regex(r"^\s*([^@\s]+)@([^@\s]+?)\s*$")


@dataclass(frozen=True, slots=True)
class SharedInboxRecipient:
  local_part: str
  """The company_inboxes.local_part candidate, lowercased, without any +tag."""
  tag: str | None
  """Plus-address tag (the part after the first `+`), lowercased; None when absent or empty."""


def extract_shared_recipients_for_domain(recipients: list[str], domain: str) -> list[SharedInboxRecipient]:
  """Every recipient on our inbound domain, in order, split at the first `+` (RFC 5233 sub-addressing); duplicate
  addresses collapse to one. One mail can name the same inbox twice with different tags, or two inboxes at once
  (#2181)."""
  normalized = domain.lower()
  seen: set[str] = set()
  out: list[SharedInboxRecipient] = []
  for addr in recipients:
    match = _ADDRESS.match(addr)
    if not match:
      continue
    raw_local, addr_domain = match.group(1), match.group(2)
    if addr_domain.lower() != normalized:
      continue
    lower = raw_local.lower()
    if lower in seen:
      continue
    seen.add(lower)
    plus = lower.find("+")
    if plus == -1:
      out.append(SharedInboxRecipient(lower, None))
      continue
    tag = lower[plus + 1 :]
    out.append(SharedInboxRecipient(lower[:plus], tag or None))
  return out


def extract_local_part_for_domain(recipients: list[str], domain: str) -> SharedInboxRecipient | None:
  """The first shared-domain recipient, or None."""
  found = extract_shared_recipients_for_domain(recipients, domain)
  return found[0] if found else None


@dataclass(frozen=True, slots=True)
class SharedInboxTarget:
  local_part: str
  tags: list[str]


def group_shared_recipients_by_inbox(recipients: list[SharedInboxRecipient]) -> list[SharedInboxTarget]:
  """Recipients grouped by inbox local part, tags in first-seen order."""
  by_local_part: dict[str, list[str]] = {}
  for r in recipients:
    tags = by_local_part.setdefault(r.local_part, [])
    if r.tag is not None and r.tag not in tags:
      tags.append(r.tag)
  return [SharedInboxTarget(local_part, tags) for local_part, tags in by_local_part.items()]


type InboxKindHint = Literal["supplier_invoice", "receipt"]

KNOWN_INBOX_TAGS: tuple[str, ...] = ("lev", "ver")
"""The documented plus-address tags. Anything else is sender-typed free text."""


def kind_hint_from_tag(tag: str | None) -> InboxKindHint | None:
  """`+lev` (leverantörsfaktura) and `+ver` (verifikation/underlag); anything else routes with no hint."""
  if tag == "lev":
    return "supplier_invoice"
  if tag == "ver":
    return "receipt"
  return None


def split_known_inbox_tags(tags: list[str]) -> tuple[list[str], int]:
  """The documented tags (a closed vocabulary, safe to store) and a count of the rest, which is never stored."""
  known: list[str] = []
  unknown = 0
  for tag in tags:
    if tag in KNOWN_INBOX_TAGS:
      known.append(tag)
    else:
      unknown += 1
  return known, unknown


def resolve_kind_hint_for_tags(tags: list[str]) -> tuple[InboxKindHint | None, bool]:
  """The one kind hint for a mail that reached the same inbox under several tags, and whether they conflicted:
  distinct documented tags (+lev and +ver on one mail) say nothing usable."""
  hints: list[InboxKindHint] = []
  for tag in tags:
    hint = kind_hint_from_tag(tag)
    if hint and hint not in hints:
      hints.append(hint)
  if len(hints) > 1:
    return None, True
  return (hints[0] if hints else None), False


def parse_recipients(recipients: list[str]) -> list[tuple[str, str]]:
  """Every parseable recipient as (local part, domain), lowercased, in order."""
  parsed: list[tuple[str, str]] = []
  for addr in recipients:
    match = _ADDRESS.match(addr)
    if match:
      parsed.append((match.group(1).lower(), match.group(2).lower()))
  return parsed


def is_email_received_event(event: Any) -> bool:
  return isinstance(event, dict) and event.get("type") == "email.received"


MINUTE_CAP_REDELIVERY_WINDOW_MS = 60 * 60 * 1000
"""How long a mail over the inbox's per-minute cap is handed back to Resend instead of being dropped. Resend retries a
failed delivery after 5 seconds, 5 minutes, 30 minutes, 2 hours, 5 hours and 10 hours: inside the first hour the next
attempt lands after the minute window has turned, so a burst (an agent forwarding 40 receipts in 20 seconds, crm#1783)
comes in a few minutes late instead of not at all. A mail still over the cap after that belongs to a sustained flood: it
is dropped and recorded, so the cap keeps bounding what a flood costs."""


def may_redeliver_over_minute_cap(received_at: str | None, now: float | None = None) -> bool:
  """Whether a mail Resend received at `received_at` may still be handed back for redelivery. An unreadable time counts
  as too old: the drop is the outcome that always leaves a record. `now` is milliseconds since the epoch."""
  received = js_date_parse_ms(received_at) if received_at else None
  if received is None:
    return False
  return (time.time() * 1000 if now is None else now) - received < MINUTE_CAP_REDELIVERY_WINDOW_MS


def base_content_type(content_type: str | None) -> str:
  """A content type without its parameters, lowercased: "Text/Calendar; method=REQUEST" is "text/calendar"."""
  return js_trim((content_type or "").split(";")[0]).lower()


def is_plain_text_part(content_type: str | None) -> bool:
  """A text/plain part of a mail: its plain-text alternative, or a client's ATT00001.txt. Never underlag the inbox takes,
  and next to any other part of the same mail it says nothing that part does not."""
  return base_content_type(content_type) == "text/plain"


# Parts a mail carries for the mail's own sake: a calendar invite, an S/MIME or PGP signature and its key, a contact
# card, a delivery report. A closed list on purpose: a type the inbox merely does not take (a TIFF, a ZIP, an XML
# e-invoice) may be the receipt in a format to send again, and keeps its rejection row.
_MAIL_MACHINERY_TYPES = frozenset(
  {
    "text/calendar",
    "application/ics",
    "application/pkcs7-signature",
    "application/x-pkcs7-signature",
    "application/pgp-signature",
    "application/pgp-keys",
    "text/vcard",
    "text/x-vcard",
    "message/delivery-status",
    "message/disposition-notification",
    "text/rfc822-headers",
  }
)


def is_mail_machinery_part(content_type: str | None) -> bool:
  return base_content_type(content_type) in _MAIL_MACHINERY_TYPES
