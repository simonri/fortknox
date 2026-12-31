"""The deferred worker of the WhatsApp channel: inbound rows become Underlag items, combined acks, clarifying questions and answers (port
of src/extensions/general/whatsapp-inbox/lib/process-inbound.ts; the ack is in burst.py, the answers in answers.py).

The webhook persists rows and answers fast; this runs right after its commit (kick_inbound_processing) or from the minute's sweep. The
whatsapp_messages row is the durable job record, and its claim makes redelivered webhooks and sweep re-claims safe to race.

Reply model: media items are filed one by one, but the receipt ack is debounced per conversation. Every burst invocation waits for its own
deadline and tries the pending_ack claim; the one winner sends one message. Rejections go out at once, per item.

Failure policy: nothing here makes Meta retry. Rejected and rate-limited content is answered in the chat and ends as 'skipped'; a real
failure ends as 'error' with one M18 to the person, and a file over the size cap with M29, which names the cap."""

import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.bookkeeping.document_content import compute_sha256
from api.common.dates import today_iso_stockholm
from api.common.js_error import error_message, js_slice
from api.common.logger import create_logger
from api.rate_limit.inbox import InboxLimitResult
from api.supplier_invoices import inbox_common
from api.supplier_invoices import upload_and_extract as pipeline
from api.transactions.payments.order_release import keep_written
from api.whatsapp import company_question, graph_api, repository
from api.whatsapp.answers import process_answer_message
from api.whatsapp.arrival import record_whatsapp_arrival
from api.whatsapp.burst import finalize_burst
from api.whatsapp.chat_mime import CHAT_ALLOWED_MIME_TYPES, normalize_chat_mime
from api.whatsapp.company_question import CompanyChoiceVia, drain_parked_rows, notify_expired_parked_rows
from api.whatsapp.conversation import (
  COMPANY_PIN_TTL,
  STAGED_AWAITING_COMPANY,
  ConversationPatch,
  extract_recipient,
  get_or_create_conversation,
  greeting_throttled,
  load_conversation,
  mark_recent_question,
  parse_iso,
  resolve_recipient,
  update_conversation,
)
from api.whatsapp.graph_api import MAX_MEDIA_BYTES, MediaTooLargeError, ReplyBase
from api.whatsapp.item_context import append_question_history, update_item_context
from api.whatsapp.messages import Template, bot_copy
from api.whatsapp.routing import resolve_routed_company
from api.whatsapp.rows import Conversation, ConversationContext, Message, PhoneLink, iso_ms
from api.whatsapp.worker_steps import finish, keep_or_drop, load_link, reply_to, say

log = create_logger("whatsapp-inbox/process-inbound")

PROCESS_ACTOR: Final = "whatsapp.process_inbound"

# M17 goes out at most once per this window per sender, not once per file.
_RATE_LIMIT_NOTICE_WINDOW: Final = timedelta(minutes=10)
# Upper bound on how long a burst invocation waits for its own deadline.
_MAX_DEBOUNCE_WAIT: Final = timedelta(seconds=15)
# The sliding pin is refreshed at most this often.
_PIN_REFRESH_INTERVAL: Final = timedelta(minutes=1)

_EXTENSION_FOR_MIME: Final = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "application/pdf": "pdf"}


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
  kind: Literal["media_processed", "media_staged", "answer", "none"]
  conversation_id: UUID | None = None


_NOTHING: Final = ProcessOutcome("none")


async def send_error_notice_once(session: AsyncSession, *, to: str, reply: ReplyBase) -> bool:
  """Tell the sender their file failed, at most once per message; False when a notice already went out. Read off the outbound row rather
  than the attempt counter: a first attempt that died with its worker still counted, and the sender would never hear of that receipt."""
  if reply.correlation_id and await repository.error_notice_sent(session, reply.correlation_id, Template.M18_ERROR):
    return False
  await say(session, to, bot_copy("sv").m18_error(), Template.M18_ERROR, reply)
  return True


# ── Company resolution ────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Resolved:
  company_id: UUID
  via: Literal["button", "list", "numbered", "pin", "default", "single"]


async def _resolve_company(
  session: AsyncSession, link: PhoneLink, conversation: Conversation | None, chosen_via: CompanyChoiceVia | None
) -> _Resolved | Literal["transient_error"] | None:
  """The routing ladder (routing.py) plus the pin's sliding TTL. None means the company has to be asked for."""
  now = datetime.now(UTC)
  routed = await resolve_routed_company(session, link, conversation, now)
  if routed is None or routed == "transient_error":
    return routed
  if routed.via != "pin" or conversation is None:
    return _Resolved(routed.company_id, routed.via)
  if parse_iso(conversation.context["pin_expires_at"]) - now < COMPANY_PIN_TTL - _PIN_REFRESH_INTERVAL:
    expires_at = iso_ms(now + COMPANY_PIN_TTL)
    await update_conversation(session, conversation, lambda _current, context: {"context": {**context, "pin_expires_at": expires_at}})
  return _Resolved(routed.company_id, chosen_via or "pin")


def _has_dead_company_question(conversation: Conversation) -> bool:
  """Whether a company question is still open on the conversation, in any shape it survives in: the state, the options kept past the 48h
  TTL for a late reply, or the question in flight. Once the sender has a single company none of them can be answered."""
  context = conversation.context
  return conversation.state == "awaiting_company" or bool(context.get("company_options")) or (context.get("pending_question") or {}).get("type") == "company"


async def _release_dead_question(session: AsyncSession, conversation: Conversation, to: str, reply: ReplyBase) -> None:
  """The sender's other companies are archived or gone, so a company question asked earlier will never be asked again: the receipts parked
  behind it are re-opened, to file into the one live company, and the question is cleared. Not done for a pin or a default: those the
  sender can still change."""
  where = {"conversationId": str(conversation.id)}
  drained = await drain_parked_rows(session, conversation.id)
  await keep_written(session)
  if drained.reopened_ids:
    log.info("re-opened receipts parked behind an unaskable company question", {**where, "count": len(drained.reopened_ids)})
    kick_inbound_processing(drained.reopened_ids)
  if drained.failed:
    # The dead question is still cleared: that is what turns the parked rows into orphans the sweep re-opens.
    log.error("single-company drain failed; rows stay parked for the sweep", None, where)
  await notify_expired_parked_rows(session, to=to, reply=reply, expired_count=drained.expired_count)
  if not _has_dead_company_question(conversation):
    return

  def cleared(current: Conversation, context: ConversationContext) -> ConversationPatch | None:
    if not _has_dead_company_question(current):
      return None
    context.pop("company_options", None)
    if (context.get("pending_question") or {}).get("type") == "company":
      del context["pending_question"]
    return {"state": "idle" if current.state == "awaiting_company" else current.state, "context": context}

  # Left in place it would turn every typed word into a retry that offers the archived company again.
  await update_conversation(session, conversation, cleared)
  log.info("cleared the dead company question on a single-company conversation", where)


async def _park(session: AsyncSession, row: Message, link: PhoneLink, conversation: Conversation, to: str, reply: ReplyBase) -> ProcessOutcome:
  """Park the row, which is itself the staged media reference, and ask the company question once per episode."""
  await finish(session, row, "skipped", error=STAGED_AWAITING_COMPANY)
  parked = await repository.count_parked_messages(session, conversation.id, parked=STAGED_AWAITING_COMPANY)
  asked = await company_question.ask_company_question(
    session, conversation=conversation, link=link, to=to, reply=reply, staged_count=1 if parked is None else parked
  )
  if asked == "transient_error":
    # The options could not be loaded: the row goes back to the sweep instead of waiting behind a question that was never asked.
    await repository.update_parked_messages(session, [row.id], parked=STAGED_AWAITING_COMPANY, status="received", marker=None)
    return _NOTHING
  return ProcessOutcome("media_staged", conversation.id)


# ── Media intake ──────────────────────────────────────────────────────────────────────────────────────────────────


async def _drop_rate_limited(session: AsyncSession, row: Message, company_id: UUID, limit: InboxLimitResult, to: str, reply: ReplyBase) -> None:
  """Over the company's intake quota: recorded, answered and dropped."""
  try:
    await append_processing_history_with_session(
      session,
      AppendEventInput(
        company_id=company_id,
        correlation_id=row.correlation_id or row.id,
        aggregate_type="System",
        aggregate_id=row.id,
        event_type="RateLimitedDropped",
        payload={"channel": "whatsapp", "scope": limit.scope, "retry_after_sec": limit.retry_after_sec, "whatsapp_message_id": str(row.id)},
        actor={"type": "system", "id": "whatsapp-inbound"},
        occurred_at=datetime.now(UTC),
      ),
    )
  except Exception as err:
    log.error("RateLimitedDropped append failed", err)  # noqa: TRY400 (the TS log line)

  notices = [Template.M17_RATE_LIMITED, Template.M17_RATE_LIMITED_DAY]
  since = datetime.now(UTC) - _RATE_LIMIT_NOTICE_WINDOW
  if row.sender_phone_hash and not (await repository.read_sent_templates(session, row.sender_phone_hash, notices, since, 1)).rows:
    copy = bot_copy("sv")
    if limit.scope == "day":
      # The day's quota resets at midnight in Stockholm, so the minutes would be false.
      await say(session, to, copy.m17_rate_limited_day(), Template.M17_RATE_LIMITED_DAY, reply)
    else:
      seconds = 600 if limit.retry_after_sec is None else limit.retry_after_sec
      await say(session, to, copy.m17_rate_limited(minutes=max(1, math.ceil(seconds / 60))), Template.M17_RATE_LIMITED, reply)
  await finish(session, row, "skipped", error="Rate limited")


async def _resolve_resend_question(session: AsyncSession, conversation: Conversation) -> None:
  """A new file while a re-send question is open answers it: the new item supersedes the unreadable one, whose archived document cannot be
  swapped."""
  pending: dict[str, Any] = conversation.context.get("pending_question") or {}
  if conversation.state != "awaiting_resend" or pending.get("type") != "resend" or not pending.get("inbox_item_id"):
    return
  item_id, asked_at = pending["inbox_item_id"], pending["asked_at"]
  await update_item_context(
    session,
    UUID(item_id),
    lambda context: {
      **context,
      "quality": {"resend_requested_at": (context.get("quality") or {}).get("resend_requested_at") or asked_at, "resent": True, "superseded": True},
      "pending_question": {**(context.get("pending_question") or {"type": "resend", "asked_at": asked_at}), "status": "answered"},
    },
  )

  def answered(_current: Conversation, context: ConversationContext) -> ConversationPatch:
    context["recent_questions"] = mark_recent_question(context, item_id, "answered")
    context.pop("pending_question", None)
    return {"state": "idle", "context": context}

  await update_conversation(session, conversation, answered)
  await append_question_history(session, inbox_item_id=UUID(item_id), event_type="ChannelQuestionAnswered", question_type="resend")


async def _file_receipt(
  session: AsyncSession, row: Message, link: PhoneLink, conversation: Conversation | None, resolved: _Resolved, to: str, reply: ReplyBase
) -> None:
  """Archive the file and create its Underlag item. No ack for it here: the burst's winner sends one for all of it."""
  assert row.media_id
  company_id = resolved.company_id
  await keep_written(session)
  media = await graph_api.download_media(row.media_id)
  duplicate = await repository.find_document_by_hash(session, company_id, compute_sha256(media.data))
  if duplicate:
    # The receipt is already archived; the message still arrived.
    await record_whatsapp_arrival(session, row=row, link=link, company_id=company_id, document_id=duplicate)
    await say(session, to, bot_copy("sv").m4_duplicate(), Template.M4_DUPLICATE, reply)
    await finish(session, row, "skipped", error="Duplicate document (sha256)")
    return

  mime = normalize_chat_mime(row.media_mime)
  filename = row.media_filename or f"whatsapp-{today_iso_stockholm()}.{_EXTENSION_FOR_MIME.get(mime, 'bin')}"
  try:
    filed = await pipeline.upload_and_extract(
      session,
      str(link.user_id),
      str(company_id),
      {"name": filename, "buffer": media.data, "type": mime},
      "whatsapp",
      opts={"channelMeta": {"whatsappMessageId": str(row.id), "caption": row.body_text}, "actorId": "whatsapp-inbound"},
    )
  except Exception:
    # The message is a unique key of the items: a concurrent worker that got there first is a success, not a failure.
    await keep_or_drop(session)
    adopted = await repository.find_item_of_message(session, row.id)
    if adopted is None:
      raise
    await finish(session, row, "done", inbox_item_id=adopted)
    return

  item_id = UUID(str(filed["inbox_item_id"]))
  await record_whatsapp_arrival(session, row=row, link=link, company_id=company_id, document_id=UUID(str(filed["document_id"])), inbox_item_id=item_id)
  await update_item_context(session, item_id, lambda context: {**context, "company_selected_via": resolved.via})
  await keep_written(session)
  if conversation:
    await _resolve_resend_question(session, conversation)
  await finish(session, row, "done", inbox_item_id=item_id)


async def _take_in(session: AsyncSession, row: Message, link: PhoneLink, to: str, reply: ReplyBase, chosen_via: CompanyChoiceVia | None) -> ProcessOutcome:
  if row.conversation_id:
    conversation = await load_conversation(session, row.conversation_id)
  else:
    conversation = await get_or_create_conversation(session, link.id)
  processed = ProcessOutcome("media_processed", conversation.id if conversation else None)

  # Before anything is parked: junk never is.
  mime = normalize_chat_mime(row.media_mime)
  if mime not in CHAT_ALLOWED_MIME_TYPES:
    await say(session, to, bot_copy("sv").m15_unsupported(), Template.M15_UNSUPPORTED, reply)
    await finish(session, row, "skipped", error=f"Unsupported media type: {mime or 'unknown'}")
    return processed

  resolved = await _resolve_company(session, link, conversation, chosen_via)
  if resolved == "transient_error":
    # The claim is released untouched: the sweep runs the row again within a minute and gives up after its attempts, with an M18.
    await repository.release_message(session, row.id)
    return _NOTHING
  if resolved is None:
    if conversation is None:
      await finish(session, row, "error", error="No conversation available for company question")
      return _NOTHING
    return await _park(session, row, link, conversation, to, reply)
  if resolved.via == "single" and conversation:
    await _release_dead_question(session, conversation, to, reply)

  limit = await inbox_common.check_inbox_quota(session, str(resolved.company_id))
  if not limit.ok:
    await _drop_rate_limited(session, row, resolved.company_id, limit, to, reply)
    return processed

  # A sweep re-claim that raced a live worker adopts the winner's item: the archived document of a second one could never be deleted.
  if adopted := await repository.find_item_of_message(session, row.id):
    await finish(session, row, "done", inbox_item_id=adopted)
  else:
    await _file_receipt(session, row, link, conversation, resolved, to, reply)
  return processed


async def _active_sender(session: AsyncSession, row: Message, reply: ReplyBase) -> tuple[PhoneLink, str] | None:
  """The link a media row came through and its reply address. None when there is nobody to file it for, once the row says so and the
  sender, where one can still be reached, has been told."""
  if row.phone_link_id is None or not row.media_id:
    await finish(session, row, "error", error="Message row is missing link or media reference")
    link = await load_link(session, row.phone_link_id) if row.phone_link_id else None
    to = resolve_recipient(row.raw_payload, link) if link and not link.revoked_at else None
    if to:
      await send_error_notice_once(session, to=to, reply=reply)
    return None

  if row.wamid:
    await graph_api.mark_read_with_typing(row.wamid)
  link = await load_link(session, row.phone_link_id)
  if link is None or link.revoked_at:
    await finish(session, row, "skipped", error="Phone link revoked before processing")
    # The number is not linked now, so that is the accurate reply, throttled as the greeting of an unknown sender.
    to = resolve_recipient(row.raw_payload, link) if link else extract_recipient(row.raw_payload)
    if to and row.sender_phone_hash and not await greeting_throttled(session, row.sender_phone_hash):
      await say(session, to, bot_copy("sv").m1_unlinked(), Template.M1_UNLINKED, reply)
    return None
  to = resolve_recipient(row.raw_payload, link)
  if to is None:
    await finish(session, row, "error", error="No reply address for message row")
    return None
  return link, to


async def _record_failure(session: AsyncSession, row: Message, err: Exception, to: str | None, reply: ReplyBase) -> None:
  attempt = {"messageId": str(row.id), "attempt": row.attempts + 1}
  # Our own size cap refused the file: nothing failed, and M18's "try again" can never come true for it.
  too_large = isinstance(err, MediaTooLargeError)
  if too_large:
    log.warn("WhatsApp file over the size limit", {**attempt, "maxBytes": MAX_MEDIA_BYTES})
  else:
    log.error("WhatsApp intake processing failed", err, attempt)
  try:
    await finish(session, row, "error", error=js_slice(error_message(err), 500))
    if to and too_large:
      await say(session, to, bot_copy("sv").m29_file_too_large(max_mb=MAX_MEDIA_BYTES // (1024 * 1024)), Template.M29_FILE_TOO_LARGE, reply)
    elif to:
      await send_error_notice_once(session, to=to, reply=reply)
  except Exception as inner:
    log.error("Failed to record WhatsApp processing error", inner, {"messageId": str(row.id)})  # noqa: TRY400 (the TS log line)


async def _process_media(session: AsyncSession, row: Message, chosen_via: CompanyChoiceVia | None) -> ProcessOutcome:
  reply = reply_to(row)
  to: str | None = None
  try:
    sender = await _active_sender(session, row, reply)
    if sender is None:
      return _NOTHING
    link, to = sender
    return await _take_in(session, row, link, to, reply, chosen_via)
  except Exception as err:
    await keep_or_drop(session)
    await _record_failure(session, row, err, to, reply)
    return ProcessOutcome("media_processed", row.conversation_id)


# ── Entry points ──────────────────────────────────────────────────────────────────────────────────────────────────


async def process_inbound_message(session: AsyncSession, message_id: UUID, *, company_selected_via: CompanyChoiceVia | None = None) -> ProcessOutcome:
  """Process one inbound message end to end, media intake or text answer. Never raises. `company_selected_via` is set for rows re-opened by
  a company answer: their items record how the company was chosen instead of a plain 'pin'."""
  found = (await repository.find_message(session, message_id)).first
  if found is None:
    return _NOTHING
  row = Message.of(found)
  claimed = await repository.claim_message(session, message_id, row.attempts + 1)
  await keep_written(session)
  if claimed.first is None:
    return _NOTHING
  if row.message_type == "text":
    conversation_id = await process_answer_message(session, row)
    outcome = ProcessOutcome("answer", conversation_id) if conversation_id else _NOTHING
  else:
    outcome = await _process_media(session, row, company_selected_via)
  await keep_written(session)
  return outcome


async def _sleep(wait: timedelta) -> None:
  await asyncio.sleep(wait.total_seconds())


async def run_inbound_processing(session: AsyncSession, message_ids: Sequence[UUID], *, company_selected_via: CompanyChoiceVia | None = None) -> None:
  """Process the rows, then finalize the burst ack of every touched conversation. Never raises: the sweep re-claims 'received' rows, so a
  failure here is latency, never a lost message."""
  try:
    touched: dict[UUID, None] = {}
    for message_id in message_ids:
      outcome = await process_inbound_message(session, message_id, company_selected_via=company_selected_via)
      if outcome.kind == "media_processed" and outcome.conversation_id:
        touched[outcome.conversation_id] = None
    for conversation_id in touched:
      conversation = await load_conversation(session, conversation_id)
      await keep_written(session)
      if conversation is None or not conversation.pending_ack:
        continue
      # This invocation's own deadline. When a newer message has pushed it forward meanwhile the claim fails, and that one's wins.
      if conversation.debounce_until and (wait := conversation.debounce_until - datetime.now(UTC)) > timedelta(0):
        await _sleep(min(wait, _MAX_DEBOUNCE_WAIT))
      await finalize_burst(session, conversation_id)
      await keep_written(session)
  except Exception as err:
    await keep_or_drop(session)
    log.warn("deferred WhatsApp processing failed; sweep will retry", {"error": error_message(err)})


def kick_inbound_processing(message_ids: Sequence[UUID], *, company_selected_via: CompanyChoiceVia | None = None) -> None:
  """Process these message rows once the caller's transaction has committed, on the worker. Never raises: what is not kicked the sweep
  picks up."""
  if not message_ids:
    return
  from api.worker import enqueue_job

  try:
    enqueue_job(PROCESS_ACTOR, [str(message_id) for message_id in message_ids], company_selected_via=company_selected_via)
  except RuntimeError as err:
    log.warn("WhatsApp processing could not be scheduled; sweep will retry", {"error": error_message(err)})
