"""A free-text message read as the answer to a receipt question: the only path that may reach the model (the answer half of
src/extensions/general/whatsapp-inbox/lib/process-inbound.ts)."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message, js_slice
from api.common.logger import create_logger
from api.common.shared_types import InboxChannelContext, InboxChannelContextRepresentation
from api.common.zod import js_trim
from api.rate_limit import agent as agent_rate_limit
from api.transactions.payments.order_release import keep_written
from api.whatsapp import interpret_answer, list_question, list_question_offers, list_question_replies, repository
from api.whatsapp.burst import ask_next_queued_question
from api.whatsapp.conversation import (
  AnswerTarget,
  ConversationPatch,
  load_conversation,
  mark_recent_question,
  resolve_answer_target,
  resolve_recipient,
  update_conversation,
)
from api.whatsapp.interpret_answer import AnswerParticipant, ChatAnswer
from api.whatsapp.item_context import append_question_history, load_item_context, update_item_context
from api.whatsapp.messages import Template, bot_copy
from api.whatsapp.rows import Conversation, ConversationContext, Message, iso_ms
from api.whatsapp.worker_steps import finish, keep_or_drop, load_link, reply_to, say

log = create_logger("whatsapp-inbox/process-inbound")

# "No" to the representation question, exactly this: it needs no reading.
_DENIAL: Final = "nej"


def _participant_list(participants: Sequence[AnswerParticipant]) -> str:
  return ", ".join(f"{p.name} ({p.company})" if p.company else p.name for p in participants)


def _settled(context: InboxChannelContext, *, still_open: bool = False) -> InboxChannelContext:
  """The item's context with its question answered, or left open for the half of the answer that is missing."""
  settled = context.copy()
  pending = settled.pop("pending_question", None)
  if pending:
    settled["pending_question"] = {**pending, "status": "open" if still_open else "answered"}
  return settled


async def _append_note(session: AsyncSession, item_id: UUID, text: str) -> None:
  """Add a chat line to the item's note, keeping what is already there."""

  def noted(context: InboxChannelContext) -> InboxChannelContext:
    before = context.get("user_note")
    return {**context, "user_note": f"{before}\n{text}" if before else text}

  await update_item_context(session, item_id, noted)


@dataclass(frozen=True, slots=True)
class _Applied:
  confirmation: str
  template: Template
  # Participants without a purpose: the question stays open for exactly one targeted follow-up.
  keep_open: bool = False


async def _apply_representation(session: AsyncSession, item_id: UUID, text: str, answer: ChatAnswer | None, denied: bool) -> _Applied:
  copy = bot_copy("sv")
  bare: InboxChannelContextRepresentation = {
    "participants": [],
    "purpose": None,
    "event_date": None,
    "raw_answer": text,
    "answered_at": iso_ms(datetime.now(UTC)),
  }
  if denied or (answer and answer.is_denial):
    await update_item_context(session, item_id, lambda context: {**_settled(context), "representation": {**bare, "denied": True}})
    return _Applied(copy.m8_rep_denied(), Template.M8_REP_DENIED)

  participants = (answer.participants if answer else None) or []
  if answer is None or not (participants or answer.purpose):
    await update_item_context(session, item_id, lambda context: {**_settled(context), "user_note": text, "representation": bare})
    return _Applied(copy.m8_rep_partial(), Template.M8_REP_PARTIAL)

  # Skatteverket wants participants and purpose. Names alone are asked about once more, and only once: when an earlier answer already
  # wrote a representation block, whatever is there is taken.
  context = await load_item_context(session, item_id)
  earlier = context.get("representation")
  keep_open = earlier is None and bool(participants) and not answer.purpose
  purpose, event_date = answer.purpose, answer.event_date
  if earlier:
    # A follow-up must not erase what was captured before.
    purpose = purpose if purpose is not None else earlier.get("purpose")
    event_date = event_date if event_date is not None else earlier.get("event_date")
  representation: InboxChannelContextRepresentation = {
    "participants": [{"name": p.name, "company": p.company} for p in participants],
    "purpose": purpose,
    "event_date": event_date,
    "raw_answer": f"{earlier['raw_answer']}\n{text}" if earlier else text,
    "answered_at": bare["answered_at"],
  }
  answered: InboxChannelContext = {**_settled(context, still_open=keep_open), "representation": representation}
  if answer.note:
    answered["user_note"] = answer.note
  await repository.write_item_context(session, item_id, answered)
  names = _participant_list(participants)
  if keep_open:
    return _Applied(copy.m8_rep_need_purpose(participants=names), Template.M8_REP_NEED_PURPOSE, keep_open=True)
  return _Applied(copy.m8_rep_confirmed(participants=names, purpose=answer.purpose), Template.M8_REP_CONFIRMED)


async def _apply_context(session: AsyncSession, item_id: UUID, text: str, answer: ChatAnswer | None) -> _Applied:
  """The note is the model's paraphrase, so what the person wrote is kept next to it: the only other copy is the message's body_text,
  which the retention cron purges."""
  note = (answer.note if answer else None) or text
  answered_at = iso_ms(datetime.now(UTC))
  await update_item_context(
    session, item_id, lambda context: {**_settled(context), "user_note": note, "context_answer": {"raw_answer": text, "answered_at": answered_at}}
  )
  return _Applied(bot_copy("sv").m10_context_confirm(), Template.M10_CONTEXT_CONFIRM)


async def _apply_answer(session: AsyncSession, target: AnswerTarget, user_id: UUID, text: str) -> _Applied:
  """One reading by the model at most. Whatever goes wrong with it, the raw text is stored: never a retry, never an error the person
  sees."""
  item_id = UUID(target.inbox_item_id)
  denied = target.type == "representation" and text.lower() == _DENIAL
  answer: ChatAnswer | None = None
  if not denied and (await agent_rate_limit.check_agent_rate_limit(session, user_id)).ok:
    await keep_written(session)
    answer = await interpret_answer.interpret_chat_answer(text, target.type)
  if target.type == "representation":
    return await _apply_representation(session, item_id, text, answer, denied)
  return await _apply_context(session, item_id, text, answer)


async def _settle(session: AsyncSession, conversation: Conversation, target: AnswerTarget, keep_open: bool) -> str:
  """Close the question on the conversation: the state it is left in. A burst or a second fragment of the answer may have written the row
  while the model read, so it is decided on fresh state."""
  state = conversation.state

  def settled(current: Conversation, context: ConversationContext) -> ConversationPatch:
    nonlocal state
    state = current.state
    context["recent_questions"] = mark_recent_question(context, target.inbox_item_id, "answered")
    # Kept open, the awaiting state stays too, so the next text reaches this receipt instead of the fallback.
    if not target.late and not keep_open and (context.get("pending_question") or {}).get("inbox_item_id") == target.inbox_item_id:
      del context["pending_question"]
      state = "idle"
    return {"state": state, "context": context}

  await update_conversation(session, conversation, settled)
  return state


def _quoted_wamid(row: Message) -> str | None:
  quoted = row.raw_payload.get("context") if isinstance(row.raw_payload, dict) else None
  wamid = quoted.get("id") if isinstance(quoted, dict) else None
  return wamid if isinstance(wamid, str) else None


async def _answer(session: AsyncSession, row: Message) -> UUID | None:
  """The conversation the text was handled in, or None when there was nothing to handle."""
  copy, reply = bot_copy("sv"), reply_to(row)
  if row.phone_link_id is None:
    await finish(session, row, "error", error="Answer row is missing link")
    return None
  link = await load_link(session, row.phone_link_id)
  if link is None or link.revoked_at:
    await finish(session, row, "skipped", error="Phone link revoked")
    return None
  to = resolve_recipient(row.raw_payload, link)
  if to is None:
    await finish(session, row, "error", error="No reply address for answer row")
    return None
  conversation = await load_conversation(session, row.conversation_id) if row.conversation_id else None
  text = js_trim(row.body_text or "")
  if conversation is None or not text:
    await finish(session, row, "skipped", error="Nothing to answer")
    return None

  quoted_wamid = _quoted_wamid(row)
  first_attempt = row.attempts == 0

  # A row the webhook marked as the reply to a list question answers that, unless it quotes a receipt's message: then it is about that
  # receipt.
  question = list_question.parse_list_question_reply_marker(row.error_message)
  if question and not (quoted_wamid and await repository.find_quoted_item(session, quoted_wamid)):
    await list_question_replies.apply_list_question_text(
      session, link=link, conversation=conversation, question=question, text=text, to=to, reply=reply, announce_ended=first_attempt
    )
    await finish(session, row, "done")
    return conversation.id

  # Words cannot answer the re-send question (it needs a sharper file), but they are about that receipt: they are kept there and the
  # question stays open, instead of being bound to some other receipt's question.
  pending: dict[str, Any] = conversation.context.get("pending_question") or {}
  if conversation.state == "awaiting_resend" and pending.get("type") == "resend" and pending.get("inbox_item_id"):
    item_id = UUID(pending["inbox_item_id"])
    await _append_note(session, item_id, text)
    await say(session, to, copy.m9_note_saved(), Template.M9_NOTE_SAVED, replace(reply, inbox_item_id=item_id))
    await finish(session, row, "done", inbox_item_id=item_id)
    return conversation.id

  target = await resolve_answer_target(session, conversation, quoted_wamid)
  if target is None:
    # The question went away between the webhook and here (expired, or answered at the same time). Not said on a re-claim: a worker that
    # died after its confirmation left the row behind, and "I did not understand" would follow that confirmation.
    if first_attempt:
      await say(session, to, copy.m16_fallback(), Template.M16_FALLBACK, reply)
    await finish(session, row, "done")
    return conversation.id

  item_id = UUID(target.inbox_item_id)
  about = replace(reply, inbox_item_id=item_id)
  if target.follow_up:
    # A quoted receipt whose question is settled: an addition, never an overwrite of the confirmed answer.
    await _append_note(session, item_id, text)
    await say(session, to, copy.m10_context_confirm(), Template.M10_CONTEXT_CONFIRM, about)
    await finish(session, row, "done", inbox_item_id=item_id)
    return conversation.id

  applied = await _apply_answer(session, target, link.user_id, text)
  state = await _settle(session, conversation, target, applied.keep_open)
  await append_question_history(
    session, inbox_item_id=item_id, event_type="ChannelQuestionAnswered", question_type=target.type, correlation_id=row.correlation_id
  )
  await say(session, to, applied.confirmation, applied.template, about)
  if state == "idle":
    await ask_next_queued_question(session, conversation.id, to, reply)
  await finish(session, row, "done", inbox_item_id=item_id)
  if state == "idle":
    # An open question from the company's question list comes last.
    await list_question_offers.offer_list_question_when_done(session, conversation.id)
  return conversation.id


async def process_answer_message(session: AsyncSession, row: Message) -> UUID | None:
  """The conversation the text was handled in, or None. Never raises. No M18 on a failure: that copy is about files."""
  try:
    return await _answer(session, row)
  except Exception as err:
    await keep_or_drop(session)
    where = {"messageId": str(row.id)}
    log.error("WhatsApp answer processing failed", err, where)  # noqa: TRY400 (the TS log line)
    try:
      await finish(session, row, "error", error=js_slice(error_message(err), 500))
    except Exception as inner:
      log.error("Failed to record WhatsApp answer error", inner, where)  # noqa: TRY400 (the TS log line)
    return None
