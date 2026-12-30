"""What the webhook does with one inbound WhatsApp message (port of the message handling in
src/extensions/general/whatsapp-inbox/index.ts).

Unknown senders get one canned, throttled greeting and are never processed further: no LLM, no media download, no content persistence.
Linked senders' messages are persisted first (the wamid partial unique index is the dedupe key against Meta's up-to-7-day redelivery)
and media and answers are deferred to the worker (process_inbound)."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.whatsapp import graph_api, list_question_offers, list_question_replies, process_inbound, repository
from api.whatsapp.chat_mime import CHAT_ALLOWED_MIME_TYPES, normalize_chat_mime
from api.whatsapp.company_question import AppliedCompanyChoice, CompanyChoiceVia, apply_company_choice
from api.whatsapp.conversation import (
  DEBOUNCE_WINDOW,
  ConversationPatch,
  bad_code_throttled,
  get_or_create_conversation,
  greeting_throttled,
  redact_raw_payload,
  resolve_answer_target,
  update_conversation,
)
from api.whatsapp.graph_api import ReplyBase
from api.whatsapp.linking import SERVICE_WINDOW, consume_link_code, create_phone_link, looks_like_link_code, lookup_active_link
from api.whatsapp.list_question import ListQuestionRef, QuestionTap, list_question_reply_marker, parse_question_button_id, pending_list_question
from api.whatsapp.messages import Template, bot_copy
from api.whatsapp.phone_crypto import hash_phone
from api.whatsapp.rows import Conversation, ConversationContext, PhoneLink
from api.whatsapp.webhook_parse import ParsedInboundMessage

log = create_logger("whatsapp-inbox")

# The pre-binding limiter caps how much handling an unbound phone can consume at all; beyond it, silence. When it cannot be reached the
# sender falls through to the greeting path, whose own throttle (greeting_throttled, bad_code_throttled) stays the outbound cap.
UNKNOWN_SENDER_MINUTE_MAX: Final = 15
UNKNOWN_SENDER_DAY_MAX: Final = 200
# Trace rows of declined messages, per phone and day: an over-quota flood must not turn the trail into a write amplifier.
DECLINE_TRACE_DAY_MAX: Final = 20

# Exact whole-message keywords (lowercase, trimmed), of text messages only, never captions.
STOP_KEYWORDS: Final = frozenset({"stopp", "stop", "avsluta"})
HELP_KEYWORDS: Final = frozenset({"hjälp", "hjalp", "help", "support", "människa", "manniska"})
START_KEYWORD: Final = "start"
# Clears the 8h company pin. The M6 confirmation teaches this word, so it is recognized in every state except awaiting_company, where
# the expected reply is a company and 'byt' gets the re-prompt.
BYT_KEYWORD: Final = "byt"

_COMPANY_DIGIT = re.compile(r"[0-9]{1,2}")


async def handle_message(session: AsyncSession, msg: ParsedInboundMessage, deferred: list[UUID]) -> None:
  """Dispatch one message on whether its sender is linked; rows for the worker are appended to `deferred`."""
  phone_hash = hash_phone(msg.sender)
  link = await lookup_active_link(session, phone_hash)
  if link == "transient_error":
    # Whether this sender is linked is unknown. Claim nothing (no trace row, no quota, no link change), so the resend is handled as if
    # this delivery never arrived.
    log.warn("phone link lookup failed; asking the sender to resend", {"wamid": msg.wamid})
    await _reply(session, msg, ReplyBase(sender_phone_hash=phone_hash), Template.M22_LOOKUP_RETRY, bot_copy("sv").m22_lookup_retry())
  elif link is None:
    await _handle_unknown_sender(session, msg, phone_hash)
  else:
    await _handle_linked_sender(session, msg, phone_hash, link, deferred)


async def _reply(session: AsyncSession, msg: ParsedInboundMessage, reply: ReplyBase, template: Template, body: str) -> None:
  await graph_api.send_text(session, to=msg.sender, body=body, template=template, reply=reply)


# ── Unknown senders ───────────────────────────────────────────────────────────────────────────────────────────────


async def _record_unknown_sender(
  session: AsyncSession, msg: ParsedInboundMessage, phone_hash: str, status: Literal["skipped", "done"], disposition: str
) -> Literal["recorded", "duplicate", "skipped"]:
  """A metadata-only trace row of a message from an unknown sender: no body, media reference, raw payload or profile name, because the
  trace must never become content persistence for someone who has not linked. With no phone link the 30-day retention pass deletes it.

  'duplicate': the wamid was persisted before (a redelivery of a message we already handled). 'skipped': the trace cap or a failed
  insert; the trail must never break the webhook."""
  try:
    # Only the declines are unbounded: a 'done' trace is bounded by its reply's throttle, and capping it would let a redelivered wamid
    # past the dedupe into a second reply.
    if status == "skipped":
      since = datetime.now(UTC) - timedelta(days=1)
      if await repository.count_unknown_sender_messages(session, phone_hash, since) >= DECLINE_TRACE_DAY_MAX:
        return "skipped"
    row = {
      "direction": "inbound",
      "wamid": msg.wamid,
      "sender_phone_hash": phone_hash,
      "message_type": msg.type,
      "processing_status": status,
      "error_message": disposition,
    }
    error = (await repository.insert_message(session, row)).error
    if not error:
      return "recorded"
    if error.get("code") == "23505":
      return "duplicate"
    log.warn("Failed to record unknown-sender trace row", {"error": error["message"], "disposition": disposition})
  except Exception as err:
    log.warn("Unknown-sender trace write errored", {"error": error_message(err)})
  return "skipped"


async def _handle_unknown_sender(session: AsyncSession, msg: ParsedInboundMessage, phone_hash: str) -> None:
  """Never downloads media, never persists content or raw payloads, never touches an LLM. The only writes are the quota counters, a
  consumed link code, trace rows and outbound reply rows. A quota that fails open relaxes none of these."""
  quota_unavailable = False
  try:
    quota = await repository.check_and_increment_sender_quota(session, phone_hash, UNKNOWN_SENDER_MINUTE_MAX, UNKNOWN_SENDER_DAY_MAX)
  except Exception as err:
    # Fail open: a transient database error must not silence a first-time sender at the linking moment. No trace row here: the path below
    # writes this message's, and a second insert would read as a redelivery.
    quota = {"ok": True}
    quota_unavailable = True
    log.warn("sender quota RPC failed; failing open to the throttled greeting path", {"error": error_message(err)})
  if not quota["ok"]:
    await _record_unknown_sender(session, msg, phone_hash, "skipped", "Unknown sender: over pre-binding quota, declined")
    return
  # A suffix, never a prefix: last_event matches these by their start.
  degraded = " (quota limiter unavailable)" if quota_unavailable else ""

  copy = bot_copy("sv")
  reply = ReplyBase(sender_phone_hash=phone_hash)

  async def answer_once(disposition: str, template: Template, body: str) -> None:
    # The trace row first: a redelivery of a message already answered dedupes on the wamid instead of earning a second reply.
    if await _record_unknown_sender(session, msg, phone_hash, "done", f"Unknown sender: {disposition}{degraded}") != "duplicate":
      await _reply(session, msg, reply, template, body)

  if msg.type == "text" and looks_like_link_code(msg.text):
    consumed = await consume_link_code(session, msg.text or "")
    if consumed == "transient_error":
      # No verdict about the code: it is unconsumed and may be valid, so the honest answer is "send it again in a moment". Without the
      # quota it sits behind M2's throttle, so a full outage stays silent.
      if quota_unavailable and await bad_code_throttled(session, phone_hash):
        return
      log.warn("link code lookup failed; asking the sender to retry", {"degraded": quota_unavailable})
      await answer_once("link code lookup failed, M21 sent", Template.M21_CODE_RETRY, copy.m21_code_retry())
      return
    if consumed is not None:
      await _link_sender(session, msg, phone_hash, consumed)
      return
    if not quota_unavailable or not await bad_code_throttled(session, phone_hash):
      await answer_once("invalid link code, M2 sent", Template.M2_BAD_CODE, copy.m2_bad_code())
      return
    # The M2 throttle declined: fall through to the throttled M1, which also says how to fetch a fresh code.

  # Anything else from an unknown number: the greeting, which carries the AI disclosure (EU AI Act Art 50).
  if await greeting_throttled(session, phone_hash, media=msg.type in ("image", "document")):
    await _record_unknown_sender(session, msg, phone_hash, "skipped", f"Unknown sender: greeting throttled, declined{degraded}")
    return
  await answer_once("greeted, M1 sent", Template.M1_UNLINKED, copy.m1_unlinked())


async def _link_sender(session: AsyncSession, msg: ParsedInboundMessage, phone_hash: str, user_id: UUID) -> None:
  created = await create_phone_link(session, user_id=user_id, phone=msg.sender, profile_name=msg.profile_name)
  # A content-free row for the code message, so a redelivery dedupes instead of falling into the keyword path.
  await repository.insert_message(
    session,
    {
      "direction": "inbound",
      "wamid": msg.wamid,
      "sender_phone_hash": phone_hash,
      "phone_link_id": created.link.id,
      "conversation_id": created.conversation_id,
      "message_type": "text",
      "processing_status": "done",
    },
  )
  # Live companies only: the greeting describes what the channel will then do, and no receipt is filed into an archived company.
  company_ids = await repository.read_live_companies(session, user_id)
  company_name = await repository.read_company_name(session, company_ids[0]) if len(company_ids) == 1 else None
  body = bot_copy("sv").m3_linked(company_name=company_name, company_count=max(len(company_ids), 1))
  reply = ReplyBase(sender_phone_hash=phone_hash, phone_link_id=created.link.id, conversation_id=created.conversation_id)
  await _reply(session, msg, reply, Template.M3_LINKED, body)


# ── Linked senders ────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CompanyChoice:
  # A typed digit, or the tapped button's or row's company id.
  choice: int | str


@dataclass(frozen=True, slots=True)
class Silence:
  """Deliberate silence. The reason is persisted on the skipped row, so support can answer "what happened" per message."""

  reason: str


MUTED: Final = Silence("Muted by stopp: message not read")
STALE_INTERACTIVE: Final = Silence("Stale interactive tap after the question closed")
IGNORABLE_TYPE: Final = Silence("Ignorable message type, no reply expected")

type Disposition = (
  Literal["media", "stop", "start", "help", "byt", "company_retry", "answer", "text_open", "voice", "unsupported", "fallback"]
  | CompanyChoice
  | QuestionTap
  # A written reply to this list question.
  | ListQuestionRef
  | Silence
)


def _is_durable(disposition: Disposition) -> bool:
  """Whether the disposition has a durable side effect (mute, pin, company routing, an answer to a list question)."""
  return disposition in ("stop", "start", "byt") or isinstance(disposition, CompanyChoice | QuestionTap)


def _company_options(conversation: Conversation | None) -> list[dict[str, str]]:
  return (conversation.context.get("company_options") or []) if conversation else []


def classify(msg: ParsedInboundMessage, muted: bool, conversation: Conversation | None) -> Disposition:
  state = conversation.state if conversation else "idle"
  # company_options outlive awaiting_company: the 48h TTL resets the state but keeps them, so a late company answer still lands.
  choice_open = state == "awaiting_company" or bool(_company_options(conversation))

  if msg.type == "text":
    return _classify_text(js_trim(msg.text or "").lower(), muted, conversation, state, choice_open)
  if muted:
    return MUTED
  match msg.type:
    case "interactive":
      # A tap on a list question's button answers that question, whatever the conversation is waiting for.
      if tap := parse_question_button_id(msg.interactive_reply_id):
        return tap
      return CompanyChoice(msg.interactive_reply_id) if choice_open and msg.interactive_reply_id else STALE_INTERACTIVE
    case "image" | "document":
      return "media" if msg.media else "unsupported"
    case "audio":
      return "voice"
    case "video" | "sticker" | "location" | "contacts":
      return "unsupported"
    case _:
      # Reactions, ephemeral, future additions: silence rather than a lecture for sending a thumbs-up.
      return IGNORABLE_TYPE


def _classify_text(words: str, muted: bool, conversation: Conversation | None, state: str, choice_open: bool) -> Disposition:
  if muted:
    return "start" if words == START_KEYWORD else MUTED
  if words in STOP_KEYWORDS:
    return "stop"
  if words in HELP_KEYWORDS:
    return "help"
  if words == START_KEYWORD:
    return "start"
  if words == BYT_KEYWORD and state != "awaiting_company":
    return "byt"
  if choice_open and _COMPANY_DIGIT.fullmatch(words):
    return CompanyChoice(int(words))
  if state == "awaiting_company":
    # A typed company name while the question is on screen: repeat the options.
    return "company_retry"
  # Words cannot answer the re-send question, but they are still about that receipt: the worker keeps them as a note.
  if state in ("awaiting_representation", "awaiting_context", "awaiting_resend"):
    return "answer"
  # Free text while a list question is in flight is its answer; the worker keeps a reply that quotes a receipt with the receipt.
  return (pending_list_question(conversation) if conversation else None) or "text_open"


async def _touch_inbound(session: AsyncSession, link: PhoneLink, conversation_id: UUID | None, now: datetime, *, arm_burst: bool) -> None:
  """last_message_at and the 24h service window, for every inbound. Media also arms the burst debounce: each file pushes the deadline
  forward, and the worker whose deadline survives claims the one ack."""
  await repository.update_link(session, link.id, {"last_message_at": now})
  if conversation_id:
    await repository.touch_conversation(session, conversation_id, now, now + SERVICE_WINDOW, now + DEBOUNCE_WINDOW if arm_burst else None)


async def _handle_linked_sender(session: AsyncSession, msg: ParsedInboundMessage, phone_hash: str, link: PhoneLink, deferred: list[UUID]) -> None:
  conversation = await get_or_create_conversation(session, link.id)
  muted = link.muted_at is not None
  disposition = classify(msg, muted, conversation)
  if disposition == "text_open":
    # Free text with no open question still answers a recent one when it quotes one of its messages or one is open within 7 days.
    target = await resolve_answer_target(session, conversation, msg.context_wamid) if conversation else None
    disposition = "answer" if target else "fallback"

  reply = ReplyBase(sender_phone_hash=phone_hash, phone_link_id=link.id, conversation_id=conversation.id if conversation else None, correlation_id=uuid4())
  # A muted sender is told the channel is paused, so nothing they send is read: no content is kept at all.
  row: dict[str, Any] = {
    "direction": "inbound",
    "wamid": msg.wamid,
    "sender_phone_hash": phone_hash,
    "phone_link_id": link.id,
    "conversation_id": reply.conversation_id,
    "message_type": msg.type,
    "body_text": msg.text if msg.type == "text" else msg.caption,
    "raw_payload": redact_raw_payload(msg.raw),
    "correlation_id": reply.correlation_id,
  }
  if _is_durable(disposition):
    await _handle_durable(session, msg, disposition, link, conversation, reply, row)
  else:
    await _handle_persist_first(
      session, msg, disposition, link, conversation, reply, {**row, "body_text": None, "raw_payload": None} if muted else row, deferred
    )


async def _handle_durable(
  session: AsyncSession,
  msg: ParsedInboundMessage,
  disposition: Disposition,
  link: PhoneLink,
  conversation: Conversation | None,
  reply: ReplyBase,
  row: dict[str, Any],
) -> None:
  """The effect first, the terminal row after. A row written 'done' up front would lose the action forever if the instance died before
  the effect: Meta's redelivery hits the wamid dedupe and the sweep never claims 'done' rows. A dropped stop is a dropped opt-out, so
  the worst case here is a repeated, idempotent effect and a duplicate confirmation."""
  if await repository.inbound_exists(session, msg.wamid):
    return
  now = datetime.now(UTC)
  copy = bot_copy("sv")
  await _touch_inbound(session, link, reply.conversation_id, now, arm_burst=False)

  if isinstance(disposition, CompanyChoice):
    if conversation is None:
      return
    await _choose_company(session, msg, disposition.choice, link, conversation, reply)
  elif isinstance(disposition, QuestionTap):
    await list_question_replies.apply_list_question_tap(session, link=link, conversation=conversation, tap=disposition, to=msg.sender, reply=reply)
  elif disposition == "byt":
    if conversation:
      await update_conversation(session, conversation, _without_pin)
    await _reply(session, msg, reply, Template.M6_BYT_PIN, copy.m6_byt_pin())
  elif disposition == "stop":
    await repository.update_link(session, link.id, {"muted_at": now})
    await _reply(session, msg, reply, Template.M11_STOP, copy.m11_stop())
  elif disposition == "start":
    if link.muted_at is not None:
      await repository.update_link(session, link.id, {"muted_at": None})
    await _reply(session, msg, reply, Template.M12_START, copy.m12_start())

  error = (await repository.insert_message(session, {**row, "processing_status": "done"})).error
  # 23505: a concurrent redelivery won the race.
  if error and error.get("code") != "23505":
    log.error("Failed to persist handled WhatsApp message", error)


def _without_pin(_current: Conversation, context: ConversationContext) -> ConversationPatch:
  context.pop("pin_expires_at", None)
  context.pop("pin_source", None)
  return {"company_id": None, "context": context}


async def _choose_company(
  session: AsyncSession, msg: ParsedInboundMessage, choice: int | str, link: PhoneLink, conversation: Conversation, reply: ReplyBase
) -> None:
  options = _company_options(conversation)
  via: CompanyChoiceVia = "numbered" if isinstance(choice, int) else "button" if len(options) <= graph_api.MAX_REPLY_BUTTONS else "list"
  applied = await apply_company_choice(session, conversation=conversation, link=link, choice=choice, via=via, to=msg.sender, reply=reply)
  if isinstance(applied, AppliedCompanyChoice):
    if applied.staged_message_ids:
      process_inbound.kick_inbound_processing(applied.staged_message_ids, company_selected_via=via)
  elif applied == "invalid_option" and options:
    # A digit outside the range is a typo, not a forged payload: silence would leave the receipts parked until they expire.
    await _reply(session, msg, reply, Template.M6_COMPANY_RETRY, bot_copy("sv").m6_company_retry(options=[option["name"] for option in options]))


async def _handle_persist_first(
  session: AsyncSession,
  msg: ParsedInboundMessage,
  disposition: Disposition,
  link: PhoneLink,
  conversation: Conversation | None,
  reply: ReplyBase,
  row: dict[str, Any],
  deferred: list[UUID],
) -> None:
  for_worker = disposition in ("media", "answer") or isinstance(disposition, ListQuestionRef)
  row["processing_status"] = "received" if for_worker else "skipped" if isinstance(disposition, Silence) else "done"
  if isinstance(disposition, Silence):
    row["error_message"] = disposition.reason
  elif isinstance(disposition, ListQuestionRef):
    row["error_message"] = list_question_reply_marker(disposition)
  if msg.media and disposition != MUTED:
    row |= {"media_id": msg.media.id, "media_mime": msg.media.mime, "media_sha256": msg.media.sha256, "media_filename": msg.media.filename}

  inserted = await repository.insert_message(session, row)
  if inserted.error:
    # 23505 is the wamid dedupe: Meta redelivered a message already handled.
    if inserted.error.get("code") != "23505":
      log.error("Failed to persist inbound WhatsApp message", inserted.error)
    return
  await _touch_inbound(session, link, reply.conversation_id, datetime.now(UTC), arm_burst=disposition == "media")

  if for_worker:
    # Extraction takes 10-60 seconds and an answer may call the LLM, while Meta expects the ack within seconds.
    if inserted.first:
      deferred.append(inserted.first["id"])
    # The instant "received" signal, only for files the pipeline will accept: junk earns M15, not a checkmark.
    if disposition == "media" and normalize_chat_mime(msg.media.mime if msg.media else None) in CHAT_ALLOWED_MIME_TYPES:
      await graph_api.send_reaction(msg.sender, msg.wamid)
    return

  copy = bot_copy("sv")
  if disposition == "company_retry" and (options := _company_options(conversation)):
    await _reply(session, msg, reply, Template.M6_COMPANY_RETRY, copy.m6_company_retry(options=[option["name"] for option in options]))
  elif disposition == "company_retry":
    await _reply(session, msg, reply, Template.M16_FALLBACK, copy.m16_fallback())
  elif disposition == "help":
    await _reply(session, msg, reply, Template.M13_HELP, copy.m13_help())
  elif disposition == "voice":
    await _reply(session, msg, reply, Template.M14_VOICE, copy.m14_voice())
  elif disposition == "unsupported":
    await _reply(session, msg, reply, Template.M15_UNSUPPORTED, copy.m15_unsupported())
  elif disposition == "fallback":
    # An open list question goes out in place of the fallback when one may be sent now. A question whose send failed is taken back and
    # nothing more is sent.
    offer = await list_question_offers.offer_list_question_on_text(session, reply.conversation_id) if reply.conversation_id else "not_sent"
    if offer == "not_sent":
      await _reply(session, msg, reply, Template.M16_FALLBACK, copy.m16_fallback())
