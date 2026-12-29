"""Parser of the Meta Cloud API webhook envelope, already signature verified (port of
src/extensions/general/whatsapp-inbox/lib/webhook-parse.ts). Extracts messages[] and statuses[] from entry[].changes[].value and
flattens them for the dispatcher.

Never raises. Anything that does not match the envelope parses to an empty result; a single message that does not match a known shape
is type 'unknown' (a safe skip) or left out rather than failing the batch. Meta adds message types over time, and a new type must not
take down intake for the whole delivery.
"""

from dataclasses import dataclass, field
from typing import Annotated, Any, Final, Literal, cast

from api.common.js_error import js_slice, js_str
from api.common.zod import OMIT, ZBool, ZNumber, ZodModel, ZString, max_len, min_len, safe_parse


class _Media(ZodModel):
  id: Annotated[ZString, min_len(1)]
  mime_type: Annotated[ZString, max_len(120)] = OMIT
  sha256: Annotated[ZString, max_len(200)] = OMIT
  filename: Annotated[ZString, max_len(500)] = OMIT
  caption: Annotated[ZString, max_len(4096)] = OMIT
  voice: ZBool = OMIT


class _InteractiveReply(ZodModel):
  id: Annotated[ZString, min_len(1), max_len(256)]
  title: Annotated[ZString, max_len(1024)] = OMIT


class _Text(ZodModel):
  body: Annotated[ZString, max_len(65536)]


class _Interactive(ZodModel):
  type: Annotated[ZString, max_len(40)] = OMIT
  button_reply: _InteractiveReply = OMIT
  list_reply: _InteractiveReply = OMIT


class _Context(ZodModel):
  id: Annotated[ZString, max_len(200)] = OMIT


class _Message(ZodModel):
  """Permissive: `type` is an open string and the per-type payloads are all optional, so an unexpected combination degrades instead
  of failing."""

  from_: Annotated[ZString, min_len(1), max_len(30)]
  id: Annotated[ZString, min_len(1), max_len(200)]
  timestamp: Annotated[ZString, max_len(30)] = OMIT
  type: Annotated[ZString, max_len(40)]
  text: _Text = OMIT
  image: _Media = OMIT
  document: _Media = OMIT
  audio: _Media = OMIT
  video: _Media = OMIT
  sticker: _Media = OMIT
  interactive: _Interactive = OMIT
  context: _Context = OMIT


class _StatusError(ZodModel):
  code: ZNumber | ZString = OMIT
  title: Annotated[ZString, max_len(300)] = OMIT
  message: Annotated[ZString, max_len(300)] = OMIT


class _Status(ZodModel):
  id: Annotated[ZString, min_len(1), max_len(200)]
  status: Annotated[ZString, max_len(40)]
  # On 'failed' statuses: the only record of why a message never reached the recipient.
  errors: list[_StatusError] = OMIT


class _Profile(ZodModel):
  name: Annotated[ZString, max_len(200)] = OMIT


class _Contact(ZodModel):
  wa_id: Annotated[ZString, max_len(30)] = OMIT
  profile: _Profile = OMIT


class _Value(ZodModel):
  messages: list[Any] = OMIT
  statuses: list[Any] = OMIT
  contacts: list[Any] = OMIT


class _Change(ZodModel):
  field: ZString = OMIT
  value: _Value = OMIT


class _Entry(ZodModel):
  changes: list[_Change] = OMIT


class _Envelope(ZodModel):
  object: ZString = OMIT
  entry: list[_Entry] = OMIT


type ParsedMessageType = Literal["text", "image", "document", "audio", "video", "sticker", "location", "contacts", "interactive", "unknown"]

_KNOWN_TYPES: Final = frozenset({"text", "image", "document", "audio", "video", "sticker", "location", "contacts", "interactive"})
_MEDIA_TYPES: Final = frozenset({"image", "document", "audio", "video", "sticker"})


@dataclass(frozen=True, slots=True)
class ParsedMedia:
  id: str
  mime: str | None
  sha256: str | None
  filename: str | None
  voice: bool


@dataclass(frozen=True, slots=True)
class ParsedInboundMessage:
  wamid: str
  sender: str
  timestamp: str | None
  type: ParsedMessageType
  # Body of a text message.
  text: str | None
  # Caption of a media message.
  caption: str | None
  media: ParsedMedia | None
  # The tapped button's or row's id.
  interactive_reply_id: str | None
  # The quoted message (context.id), when the reply quotes one.
  context_wamid: str | None
  profile_name: str | None
  # The raw value.messages[i] object.
  raw: Any


@dataclass(frozen=True, slots=True)
class ParsedStatus:
  wamid: str
  status: str
  # "code: title" of the first status error, when Meta sent one.
  error_detail: str | None


@dataclass(frozen=True, slots=True)
class ParsedWebhook:
  messages: list[ParsedInboundMessage] = field(default_factory=list)
  statuses: list[ParsedStatus] = field(default_factory=list)


def _to_message(raw: Any, profile_names: dict[str, str]) -> ParsedInboundMessage | None:
  # `from` is a Python keyword.
  parsed = safe_parse(_Message, {**raw, "from_": raw.get("from")} if isinstance(raw, dict) else raw)
  if not parsed.success or parsed.data is None:
    return None
  msg = parsed.data
  kind = cast(ParsedMessageType, msg.type if msg.type in _KNOWN_TYPES else "unknown")
  media: _Media | None = getattr(msg, kind) if kind in _MEDIA_TYPES else None

  reply_id: str | None = None
  if kind == "interactive" and msg.interactive:
    reply = msg.interactive.button_reply or msg.interactive.list_reply
    reply_id = reply.id if reply else None

  return ParsedInboundMessage(
    wamid=msg.id,
    sender=msg.from_,
    timestamp=msg.timestamp,
    type=kind,
    text=msg.text.body if kind == "text" and msg.text else None,
    caption=media.caption if media else None,
    media=ParsedMedia(id=media.id, mime=media.mime_type, sha256=media.sha256, filename=media.filename, voice=media.voice is True) if media else None,
    interactive_reply_id=reply_id,
    context_wamid=msg.context.id if msg.context else None,
    profile_name=profile_names.get(msg.from_),
    raw=raw,
  )


def _error_detail(errors: list[_StatusError] | None) -> str | None:
  if not errors:
    return None
  first = errors[0]
  parts = [js_str(part) for part in (first.code, first.message if first.title is None else first.title) if part is not None]
  return js_slice(": ".join(part for part in parts if part), 300) or None


def parse_webhook_envelope(body: Any) -> ParsedWebhook:
  """The messages and statuses of a verified webhook body, in arrival order."""
  result = ParsedWebhook()
  envelope = safe_parse(_Envelope, body)
  if not envelope.success or envelope.data is None:
    return result

  for change in (change for entry in envelope.data.entry or [] for change in entry.changes or []):
    value = change.value
    if not value:
      continue
    profile_names: dict[str, str] = {}
    for raw_contact in value.contacts or []:
      contact = safe_parse(_Contact, raw_contact).data
      if contact and contact.wa_id and contact.profile and contact.profile.name:
        profile_names[contact.wa_id] = contact.profile.name
    for raw_message in value.messages or []:
      if message := _to_message(raw_message, profile_names):
        result.messages.append(message)
    for raw_status in value.statuses or []:
      if status := safe_parse(_Status, raw_status).data:
        result.statuses.append(ParsedStatus(wamid=status.id, status=status.status, error_detail=_error_detail(status.errors)))
  return result
