"""Meta Cloud API (Graph v26.0) client of the WhatsApp channel (port of src/extensions/general/whatsapp-inbox/lib/graph-api.ts).

Plain HTTPS, deliberately no SDK: the surface is four endpoints. Every message send persists an outbound whatsapp_messages row (the
wamid from the send response). Sends are best effort: a failed one is logged and recorded as a failed row but never raises, because a
reply must never take down webhook acking or intake processing.
"""

import re
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, NamedTuple
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.fetch import FetchInit
from api.common.fetch_with_timeout import FetchTimeoutError, FetchWithTimeoutOptions, fetch_with_timeout
from api.common.js_error import error_message, js_slice
from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.common.zod import js_length, js_trim
from api.mailer.community_templates import encode_uri_component
from api.settings import settings
from api.whatsapp import repository
from api.whatsapp.messages import Template

log = create_logger("whatsapp-inbox/graph-api")

GRAPH_BASE: Final = "https://graph.facebook.com/v26.0"
SEND_TIMEOUT_MS: Final = 10_000
MEDIA_LOOKUP_TIMEOUT_MS: Final = 10_000
MEDIA_DOWNLOAD_TIMEOUT_MS: Final = 30_000

# WhatsApp caps inbound images at 5 MB and documents at 100 MB; the inbox pipeline caps everything at 10 MB.
MAX_MEDIA_BYTES: Final = 10 * 1024 * 1024


class GraphApiError(Exception):
  def __init__(self, message: str, status: int | None = None) -> None:
    super().__init__(message)
    self.status = status


class MediaTooLargeError(GraphApiError):
  """Our own MAX_MEDIA_BYTES refused the file: the sender's file is too large, nothing failed."""

  def __init__(self) -> None:
    super().__init__("Media exceeds the size limit")


def _access_token() -> str:
  if not settings.WHATSAPP_ACCESS_TOKEN:
    raise GraphApiError("WHATSAPP_ACCESS_TOKEN is not configured")
  return settings.WHATSAPP_ACCESS_TOKEN


def _phone_number_id() -> str:
  if not settings.WHATSAPP_PHONE_NUMBER_ID:
    raise GraphApiError("WHATSAPP_PHONE_NUMBER_ID is not configured")
  return settings.WHATSAPP_PHONE_NUMBER_ID


@dataclass(frozen=True, slots=True)
class ReplyBase:
  """What an outbound row carries beside its message. `inbox_item_id`: the Underlag item an ack or question concerns, so a quoted
  reply resolves back to its receipt."""

  sender_phone_hash: str | None = None
  phone_link_id: UUID | None = None
  conversation_id: UUID | None = None
  correlation_id: UUID | None = None
  inbox_item_id: UUID | None = None


type SendFailureKind = Literal["http_rejected", "transport_error"]
"""How a send failed; a caller that resends must tell them apart.

- http_rejected: Meta answered non-2xx. No wamid was issued and nothing reached the phone, so another payload can safely be tried.
- transport_error: the request raised (timeout, reset). Meta may have accepted the message first, so a resend can put a second copy on
  the phone: "unknown", never "not delivered"."""


@dataclass(frozen=True, slots=True)
class SendResult:
  ok: bool
  wamid: str | None = None
  error_detail: str | None = None
  failure: SendFailureKind | None = None


def _authorized() -> dict[str, str]:
  return {"Authorization": f"Bearer {_access_token()}"}


async def _post(payload: dict[str, Any], description: str) -> httpx.Response:
  url = f"{GRAPH_BASE}/{_phone_number_id()}/messages"
  init: FetchInit = {"method": "POST", "headers": {**_authorized(), "Content-Type": "application/json"}, "body": js_stringify(payload)}
  return await fetch_with_timeout(url, init, FetchWithTimeoutOptions(timeout_ms=SEND_TIMEOUT_MS, description=description))


async def _json_object(response: httpx.Response) -> dict[str, Any]:
  try:
    await response.aread()
    body = response.json()
  except Exception:
    return {}
  return body if isinstance(body, dict) else {}


async def _text(response: httpx.Response) -> str:
  try:
    await response.aread()
    return response.text
  except Exception:
    return ""


async def _send(payload: dict[str, Any], template: Template) -> SendResult:
  """POST one message payload. Never raises."""
  try:
    response = await _post(payload, "WhatsApp send")
    if response.is_success:
      messages = (await _json_object(response)).get("messages")
      first = messages[0] if isinstance(messages, list) and messages else None
      return SendResult(ok=True, wamid=first.get("id") if isinstance(first, dict) else None)
    detail = await _text(response)
    log.warn("WhatsApp send failed", {"status": response.status_code, "template": template, "detail": js_slice(detail, 300)})
    return SendResult(ok=False, error_detail=f"Send failed (HTTP {response.status_code}): {js_slice(detail, 250)}", failure="http_rejected")
  except Exception as err:
    message = error_message(err)
    log.warn("WhatsApp send errored", {"template": template, "error": message})
    return SendResult(ok=False, error_detail=f"Send errored: {js_slice(message, 250)}", failure="transport_error")


async def _persist_outbound(session: AsyncSession, template: Template, reply: ReplyBase, body_text: str, message_type: str, result: SendResult) -> None:
  row = {
    "direction": "outbound",
    "wamid": result.wamid,
    "sender_phone_hash": reply.sender_phone_hash,
    "phone_link_id": reply.phone_link_id,
    "conversation_id": reply.conversation_id,
    "message_type": message_type,
    "body_text": body_text,
    "raw_payload": {"template": str(template)},
    # Outbound rows are not jobs: done, so the sweep never claims them.
    "processing_status": "done",
    "delivery_status": "sent" if result.ok else "failed",
    # A failed reply must not look like a delivered one at the row level.
    "error_message": None if result.ok else (result.error_detail or "Send failed"),
    "correlation_id": reply.correlation_id,
    "inbox_item_id": reply.inbox_item_id,
  }
  try:
    await repository.insert_message(session, row)
  except Exception as err:
    log.error("Failed to persist outbound WhatsApp message row", err)  # noqa: TRY400 (the TS log line)


def _message(to: str, kind: str, content: dict[str, Any]) -> dict[str, Any]:
  return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": kind, kind: content}


async def send_text(session: AsyncSession, *, to: str, body: str, template: Template, reply: ReplyBase) -> SendResult:
  """Send a plain text message and persist the outbound row. `to` is E.164 digits without '+' (Meta's wa_id). Never raises."""
  result = await _send(_message(to, "text", {"body": body}), template)
  await _persist_outbound(session, template, reply, body, "text", result)
  return result


# ── Interactive messages ──────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ChoiceOption:
  # Sent back verbatim in the interactive reply payload.
  id: str
  title: str


# WhatsApp's hard limits.
BUTTON_TITLE_MAX: Final = 20
LIST_ROW_TITLE_MAX: Final = 24
INTERACTIVE_BODY_MAX: Final = 1024
TEXT_BODY_MAX: Final = 4096
MAX_REPLY_BUTTONS: Final = 3
MAX_LIST_ROWS: Final = 10


def truncate_title(name: str, limit: int) -> str:
  """Cut at a word boundary when one sits in the second half, and mark the cut with a single ellipsis."""
  trimmed = js_trim(name)
  if js_length(trimmed) <= limit:
    return trimmed
  cut = js_slice(trimmed, limit - 1)
  last_space = cut.rfind(" ")
  if last_space >= 0 and js_length(cut[:last_space]) >= limit // 2:
    cut = cut[:last_space]
  return f"{js_trim('.' + cut)[1:]}…"


def unique_titles(titles: Sequence[str], limit: int) -> list[str]:
  """Truncate every title and make the results unique: Meta rejects an interactive payload whose buttons or rows share a title, which
  happens with two same-named companies or two long names truncated to one prefix. A colliding entry (compared case-insensitively)
  gets its 1-based position appended: the digit the numbered text variant and the typed-digit answer path use."""
  truncated = [truncate_title(title, limit) for title in titles]
  occurrences = Counter(title.lower() for title in truncated)

  def titled(i: int) -> str:
    if occurrences[truncated[i].lower()] < 2:
      return truncated[i]
    suffix = f" {i + 1}"
    return f"{truncate_title(titles[i], limit - len(suffix))}{suffix}"

  return [titled(i) for i in range(len(titles))]


async def _send_interactive(
  session: AsyncSession, to: str, interactive: dict[str, Any], template: Template, reply: ReplyBase, body: str, options: Sequence[ChoiceOption]
) -> SendResult:
  result = await _send(_message(to, "interactive", interactive), template)
  await _persist_outbound(session, template, reply, f"{body}\n[{' | '.join(option.title for option in options)}]", "interactive", result)
  return result


async def send_reply_buttons(session: AsyncSession, *, to: str, body: str, buttons: Sequence[ChoiceOption], template: Template, reply: ReplyBase) -> SendResult:
  """Send an interactive reply-buttons message; options past MAX_REPLY_BUTTONS are dropped. Never raises."""
  shown = buttons[:MAX_REPLY_BUTTONS]
  titles = unique_titles([button.title for button in shown], BUTTON_TITLE_MAX)
  replies = [{"type": "reply", "reply": {"id": button.id, "title": title}} for button, title in zip(shown, titles, strict=True)]
  interactive = {"type": "button", "body": {"text": body}, "action": {"buttons": replies}}
  return await _send_interactive(session, to, interactive, template, reply, body, shown)


async def send_list(
  session: AsyncSession, *, to: str, body: str, button_label: str, rows: Sequence[ChoiceOption], template: Template, reply: ReplyBase
) -> SendResult:
  """Send an interactive list message; rows past MAX_LIST_ROWS are dropped. Never raises."""
  shown = rows[:MAX_LIST_ROWS]
  titles = unique_titles([row.title for row in shown], LIST_ROW_TITLE_MAX)
  sections = [{"rows": [{"id": row.id, "title": title} for row, title in zip(shown, titles, strict=True)]}]
  interactive = {"type": "list", "body": {"text": body}, "action": {"button": truncate_title(button_label, BUTTON_TITLE_MAX), "sections": sections}}
  return await _send_interactive(session, to, interactive, template, reply, body, shown)


# ── Cosmetic signals: a failure is logged and swallowed, and no outbound row is written ───────────────────────────


async def _signal(payload: dict[str, Any], what: str) -> None:
  try:
    response = await _post(payload, f"WhatsApp {what}")
    if not response.is_success:
      log.warn(f"WhatsApp {what} failed", {"status": response.status_code})
    await response.aclose()
  except Exception as err:
    log.warn(f"WhatsApp {what} errored", {"error": error_message(err)})


async def mark_read_with_typing(wamid: str) -> None:
  """Mark an inbound message read and show the typing indicator."""
  await _signal({"messaging_product": "whatsapp", "status": "read", "message_id": wamid, "typing_indicator": {"type": "text"}}, "mark-read")


# The instant "received" signal on accepted media: the check mark button, by code point so no literal emoji byte can be mangled.
RECEIVED_REACTION_EMOJI: Final = chr(0x2705)


async def send_reaction(to: str, wamid: str, emoji: str = RECEIVED_REACTION_EMOJI) -> None:
  """React to an inbound message: the "your receipt reached us" signal, sent from the webhook itself. It attaches to the sender's own
  bubble, so the debounced combined ack stays the one message per burst."""
  await _signal(_message(to, "reaction", {"message_id": wamid, "emoji": emoji}), "reaction")


# ── Media ─────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class DownloadedMedia:
  data: bytes = field(repr=False)
  mime: str | None
  file_size: int


@dataclass(frozen=True, slots=True)
class MediaFound:
  url: str
  mime_type: str | None
  file_size: float | None


@dataclass(frozen=True, slots=True)
class MediaNotFound:
  status: int
  message: str


async def _get(url: str, description: str, timeout_ms: int = MEDIA_LOOKUP_TIMEOUT_MS) -> httpx.Response:
  return await fetch_with_timeout(url, {"method": "GET", "headers": _authorized()}, FetchWithTimeoutOptions(timeout_ms=timeout_ms, description=description))


async def lookup_media(media_id: str) -> MediaFound | MediaNotFound:
  """Resolve a media id to a fresh short-lived download URL: also how a caller asks whether Meta still serves a file, which its age
  cannot tell. A non-2xx answer is a value, because the cases are different decisions: 400/404 means the file is gone for good
  (is_media_gone), 429/5xx that Meta is unwell and the id may resolve on the next pass. Transport failures and missing configuration
  raise: they say nothing about the file."""
  number = encode_uri_component(_phone_number_id())
  response = await _get(f"{GRAPH_BASE}/{encode_uri_component(media_id)}?phone_number_id={number}", "WhatsApp media lookup")
  if not response.is_success:
    await response.aclose()
    return MediaNotFound(response.status_code, f"Media lookup failed ({response.status_code})")
  body = await _json_object(response)
  if not body.get("url"):
    return MediaNotFound(response.status_code, "Media lookup returned no download URL")
  size = body.get("file_size")
  return MediaFound(url=body["url"], mime_type=body.get("mime_type"), file_size=size if isinstance(size, int | float) and not isinstance(size, bool) else None)


def is_media_gone(status: int) -> bool:
  """Whether a lookup status means the file is gone: 400 for a media id Meta no longer serves, 404 for one it never had. Everything
  else, 401 and 403 included, is about our credentials or Meta's health: retryable, never a reason to discard a receipt the sender
  believes is safe with us."""
  return status in (400, 404)


async def download_media(media_id: str) -> DownloadedMedia:
  """Download a media item through a fresh URL (about 5 minutes, resolvable again while Meta serves the id, so retries work).
  MAX_MEDIA_BYTES is enforced on the declared length and while streaming: a missing or lying header must not let an oversized file
  through. Raises GraphApiError and FetchTimeoutError: a failed download is a failed intake. A file over the cap raises
  MediaTooLargeError, so the sender can be told why."""
  lookup = await lookup_media(media_id)
  if isinstance(lookup, MediaNotFound):
    raise GraphApiError(lookup.message, lookup.status)
  if lookup.file_size is not None and lookup.file_size > MAX_MEDIA_BYTES:
    raise MediaTooLargeError()

  download = await _get(lookup.url, "WhatsApp media download", MEDIA_DOWNLOAD_TIMEOUT_MS)
  try:
    if not download.is_success:
      raise GraphApiError(f"Media download failed ({download.status_code})", download.status_code)
    declared = re.match(r"\s*\+?([0-9]+)", download.headers.get("content-length", ""))
    if declared and int(declared[1]) > MAX_MEDIA_BYTES:
      raise MediaTooLargeError()
    data = bytearray()
    async for chunk in download.aiter_bytes():
      data += chunk
      if len(data) > MAX_MEDIA_BYTES:
        raise MediaTooLargeError()
  finally:
    await download.aclose()
  return DownloadedMedia(data=bytes(data), mime=lookup.mime_type if lookup.mime_type is not None else download.headers.get("content-type"), file_size=len(data))


# ── Display number (for the wa.me deep link) ──────────────────────────────────────────────────────────────────────
#
# WHATSAPP_PHONE_NUMBER_ID is a Graph object id, not the phone number, which the wa.me link needs: it is asked of the Graph API once
# and cached. On failure the panel simply gets no deep link (the code still works).


class _DisplayNumber(NamedTuple):
  value: str
  fetched_at: float


_cached_display_number: _DisplayNumber | None = None
DISPLAY_NUMBER_TTL_SECONDS: Final = 60 * 60


async def get_display_phone_number() -> str | None:
  global _cached_display_number
  if _cached_display_number and time.monotonic() - _cached_display_number.fetched_at < DISPLAY_NUMBER_TTL_SECONDS:
    return _cached_display_number.value
  try:
    response = await _get(f"{GRAPH_BASE}/{_phone_number_id()}?fields=display_phone_number", "WhatsApp number lookup")
    if not response.is_success:
      await response.aclose()
      return None
    number = (await _json_object(response)).get("display_phone_number")
  except FetchTimeoutError:
    return None
  except Exception as err:
    log.warn("WhatsApp display number lookup errored", {"error": error_message(err)})
    return None
  digits = re.sub(r"[^0-9]", "", number) if isinstance(number, str) else ""
  if not digits:
    return None
  _cached_display_number = _DisplayNumber(digits, time.monotonic())
  return digits


def reset_display_number_cache() -> None:
  """For tests."""
  global _cached_display_number
  _cached_display_number = None
