"""One combined ack per burst with at most one clarifying question merged in, and the questions queued behind it (the ack half of
src/extensions/general/whatsapp-inbox/lib/process-inbound.ts)."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.format import format_currency
from api.common.logger import create_logger
from api.common.shared_types import InboxChannelContext
from api.common.zod import js_trim
from api.transactions.payments.order_release import keep_written
from api.whatsapp import list_question_offers, repository
from api.whatsapp.conversation import (
  MAX_QUESTIONS_PER_BURST,
  MAX_QUESTIONS_PER_DAY,
  ConversationPatch,
  QuestionType,
  append_recent_question,
  bump_budget,
  claim_ack,
  extract_recipient,
  link_recipient,
  load_conversation,
  questions_asked_today,
  service_window_open,
  update_conversation,
)
from api.whatsapp.graph_api import ReplyBase
from api.whatsapp.item_context import append_question_history, update_item_context
from api.whatsapp.messages import Template, bot_copy
from api.whatsapp.questions import QUESTION_PRIORITY, QuestionInput, Reading, evaluate_question, reading_field
from api.whatsapp.rows import Conversation, ConversationContext, Message, iso_ms
from api.whatsapp.worker_steps import keep_or_drop, load_link, say

log = create_logger("whatsapp-inbox/process-inbound")

# Rows one combined ack covers at most (a defensive bound).
_MAX_BURST_ROWS: Final = 20

_STATE_FOR_QUESTION: Final[dict[QuestionType, str]] = {
  "representation": "awaiting_representation",
  "context": "awaiting_context",
  "resend": "awaiting_resend",
}


@dataclass(frozen=True, slots=True)
class _Receipt:
  row: Message
  item_id: UUID
  company_id: UUID | None
  extracted: Reading | None
  # The reading was skipped (no AI reading on the plan, a sandbox, a PDF too long to slice).
  unread: bool
  channel_context: dict[str, Any] | None
  file_size_bytes: int | None
  # 1-based, as the ack numbers them.
  ordinal: int

  def question(self) -> QuestionType | None:
    """The question this receipt warrants. Asked once: an item that already carries one (a finalize that crashed) is left alone."""
    context = self.channel_context or {}
    if context.get("pending_question") is not None:
      return None
    caption = context.get("caption")
    return evaluate_question(
      QuestionInput(
        extracted=self.extracted,
        unread=self.unread,
        caption=caption if caption is not None else self.row.body_text,
        mime=self.row.media_mime,
        filename=self.row.media_filename,
        file_size_bytes=self.file_size_bytes,
      )
    )

  def amount(self) -> str | None:
    """The total in the document's own currency: the reading keeps it, and a EUR 250 hotel receipt is not "250 kr"."""
    total = reading_field(self.extracted, "totals", "total")
    return None if total is None else format_currency(total, js_trim(reading_field(self.extracted, "invoice", "currency") or "").upper())

  def ack_line(self) -> str:
    supplier = reading_field(self.extracted, "supplier", "name")
    merchant = next((name for name in (supplier, self.row.media_filename) if name is not None), "Kvitto")
    return f"{merchant}, {self.amount() or ('inte avläst' if self.unread else 'belopp saknas')}"


@dataclass(frozen=True, slots=True)
class _Question:
  type: QuestionType
  receipt: _Receipt


@dataclass(frozen=True, slots=True)
class _Plan:
  ask: _Question | None
  queue: list[dict[str, Any]]
  moved_to_app: list[_Question]
  # Questions this burst used of its MAX_QUESTIONS_PER_BURST: the asked one and the queued ones.
  admitted: int


async def _read_receipts(session: AsyncSession, rows: Sequence[Message]) -> list[_Receipt]:
  items = {item["id"]: item for item in (await repository.read_items_with_size(session, [row.inbox_item_id for row in rows if row.inbox_item_id])).rows}
  receipts: list[_Receipt] = []
  for ordinal, row in enumerate(rows, start=1):
    assert row.inbox_item_id is not None
    item = items.get(row.inbox_item_id, {})
    receipts.append(
      _Receipt(
        row=row,
        item_id=row.inbox_item_id,
        company_id=item.get("company_id"),
        extracted=item.get("extracted_data"),
        unread=item.get("extraction_skipped") is True,
        channel_context=item.get("channel_context"),
        file_size_bytes=item.get("file_size_bytes"),
        ordinal=ordinal,
      )
    )
  return receipts


def _plan_questions(receipts: Sequence[_Receipt], conversation: Conversation, now: datetime) -> _Plan:
  """Budgeted, one in flight: the first question is asked, the next waits in the queue, the rest go to the app."""
  candidates = [_Question(kind, receipt) for receipt in receipts if (kind := receipt.question())]
  candidates.sort(key=lambda question: (QUESTION_PRIORITY[question.type], question.receipt.ordinal))
  day_is_full = questions_asked_today(conversation.context, now) >= MAX_QUESTIONS_PER_DAY

  ask: _Question | None = None
  queue = list(conversation.context.get("question_queue") or [])
  moved: list[_Question] = []
  admitted = 0
  for question in candidates:
    if day_is_full or admitted >= MAX_QUESTIONS_PER_BURST:
      moved.append(question)
    elif ask is None and conversation.state == "idle":
      ask = question
      admitted += 1
    elif len(queue) < MAX_QUESTIONS_PER_BURST:
      queue.append({"type": question.type, "inbox_item_id": str(question.receipt.item_id)})
      admitted += 1
    else:
      moved.append(question)
  return _Plan(ask, queue, moved, admitted)


def _single_message(receipt: _Receipt, ask: QuestionType | None) -> tuple[str, Template]:
  copy = bot_copy("sv")
  if ask == "resend":
    return copy.m9_resend(), Template.M9_RESEND
  if ask == "context":
    return copy.m10_context(), Template.M10_CONTEXT
  amount = receipt.amount()
  if amount is not None:
    merchant, date = reading_field(receipt.extracted, "supplier", "name"), reading_field(receipt.extracted, "invoice", "invoiceDate")
    body, template = copy.m4_ack(merchant=merchant, amount=amount, date=date), Template.M4_ACK
  elif receipt.unread:
    # Nothing read it, so nothing is on its way: the person fills it in.
    body, template = copy.m4_ack_unread(), Template.M4_ACK_UNREAD
  else:
    body, template = copy.m4_ack_empty(), Template.M4_ACK_EMPTY
  if ask == "representation":
    return f"{body}\n\n{copy.m7_representation()}", Template.M7_REPRESENTATION
  return body, template


def _burst_message(receipts: Sequence[_Receipt], ask: _Question | None) -> tuple[str, Template]:
  copy = bot_copy("sv")
  ack = copy.m5_burst_ack(lines=[receipt.ack_line() for receipt in receipts])
  if ask is None:
    return ack, Template.M5_BURST_ACK
  ordinal = ask.receipt.ordinal
  match ask.type:
    case "representation":
      question, template = copy.m7_representation(ref=f"Kvitto {ordinal} ser ut som representation."), Template.M7_REPRESENTATION
    case "resend":
      question, template = copy.m9_resend(ordinal=ordinal), Template.M9_RESEND
    case "context":
      question, template = copy.m10_context(ordinal=ordinal), Template.M10_CONTEXT
  return f"{ack}\n\n{question}", template


def _in_flight(context: ConversationContext, kind: QuestionType, item_id: str, now: datetime) -> ConversationContext:
  """The context with this question asked now: in flight, in the recent log and on the day's budget."""
  asked = {"type": kind, "inbox_item_id": item_id, "asked_at": iso_ms(now)}
  return {
    **context,
    "pending_question": asked,
    "recent_questions": append_recent_question(context, {**asked, "status": "open"}, now),
    "budget": bump_budget(context, 1, now),
  }


async def _record_question(session: AsyncSession, kind: QuestionType, item_id: UUID, asked_at: str, *, moved_to_app: bool = False) -> None:
  def asked(context: InboxChannelContext) -> InboxChannelContext:
    noted: InboxChannelContext = {**context, "pending_question": {"type": kind, "asked_at": asked_at, "status": "moved_to_app" if moved_to_app else "open"}}
    if kind == "resend" and not moved_to_app:
      noted["quality"] = {**(context.get("quality") or {}), "resend_requested_at": asked_at}
    return noted

  await update_item_context(session, item_id, asked)
  if not moved_to_app:
    await append_question_history(session, inbox_item_id=item_id, event_type="ChannelQuestionAsked", question_type=kind)


async def _take_back(session: AsyncSession, written: Conversation, question: _Question, previous_state: str, now: datetime) -> None:
  """The send failed: undo the question, or the next unrelated text would be read as the answer to something the sender never saw."""
  asked_at, item_id = iso_ms(now), str(question.receipt.item_id)

  def unasked(current: Conversation, context: ConversationContext) -> ConversationPatch | None:
    if (context.get("pending_question") or {}).get("asked_at") != asked_at:
      return None
    del context["pending_question"]
    context["recent_questions"] = [q for q in context.get("recent_questions") or [] if not (q.get("inbox_item_id") == item_id and q["asked_at"] == asked_at)]
    context["budget"] = bump_budget(context, -1, now)
    return {"state": previous_state if current.state == _STATE_FOR_QUESTION[question.type] else current.state, "context": context}

  def unmarked(context: InboxChannelContext) -> InboxChannelContext:
    reverted = context.copy()
    if (reverted.get("pending_question") or {}).get("asked_at") == asked_at:
      del reverted["pending_question"]
    return reverted

  await update_conversation(session, written, unasked)
  await update_item_context(session, question.receipt.item_id, unmarked)


async def _finalize(session: AsyncSession, conversation_id: UUID) -> None:
  if not await claim_ack(session, conversation_id):
    return
  await keep_written(session)
  conversation = await load_conversation(session, conversation_id)
  if conversation is None:
    return
  rows = [Message.of(row) for row in (await repository.read_unacked_messages(session, conversation_id, _MAX_BURST_ROWS)).rows]
  if not rows:
    return
  now = datetime.now(UTC)
  row_ids = [row.id for row in rows]

  # Legacy rows still carry the sender's number; for the redacted ones the address comes from the link's encrypted copy.
  to = next((sender for row in rows if (sender := extract_recipient(row.raw_payload))), None)
  to = to or link_recipient(await load_link(session, conversation.phone_link_id))
  if not to or not service_window_open(conversation, now):
    # Nothing is initiated outside the 24h service window: the rows count as covered.
    await repository.mark_messages_acked(session, row_ids, now)
    return

  receipts = await _read_receipts(session, rows)
  plan = _plan_questions(receipts, conversation, now)
  ask = plan.ask
  if len(receipts) == 1:
    body, template = _single_message(receipts[0], ask.type if ask else None)
    about: UUID | None = receipts[0].item_id
  else:
    body, template = _burst_message(receipts, ask)
    about = ask.receipt.item_id if ask else None

  def acked(current: Conversation, context: ConversationContext) -> ConversationPatch:
    context = {**context, "question_queue": plan.queue}
    if ask is None:
      return {"state": current.state, "context": context, "last_outbound_at": now}
    return {"state": _STATE_FOR_QUESTION[ask.type], "context": _in_flight(context, ask.type, str(ask.receipt.item_id), now), "last_outbound_at": now}

  # Written before the send: a fast answer must find the question.
  written = await update_conversation(session, conversation, acked)
  if ask:
    await _record_question(session, ask.type, ask.receipt.item_id, iso_ms(now))
  for moved in plan.moved_to_app:
    await _record_question(session, moved.type, moved.receipt.item_id, iso_ms(now), moved_to_app=True)

  last = rows[-1]
  reply = ReplyBase(
    sender_phone_hash=last.sender_phone_hash,
    phone_link_id=conversation.phone_link_id,
    conversation_id=conversation_id,
    correlation_id=last.correlation_id,
    inbox_item_id=about,
  )
  if not (await say(session, to, body, template, reply)).ok:
    if ask and written:
      await _take_back(session, written, ask, conversation.state, now)
    log.warn("combined ack send failed; rows left unacked for the sweep", {"conversationId": str(conversation_id)})
    return
  await repository.mark_messages_acked(session, row_ids, now)
  await keep_written(session)
  # An open question from the company's question list comes after the burst's own.
  await list_question_offers.offer_list_question_after_burst(
    session, conversation_id, admitted=plan.admitted, company_ids=[receipt.company_id for receipt in receipts]
  )


async def finalize_burst(session: AsyncSession, conversation_id: UUID) -> None:
  """Claim and send the combined ack for everything processed in the burst. Safe to call speculatively: losers of the pending_ack claim,
  and claims that find nothing to ack, do nothing. Never raises."""
  try:
    await _finalize(session, conversation_id)
  except Exception as err:
    await keep_or_drop(session)
    log.error("burst finalize failed", err, {"conversationId": str(conversation_id)})  # noqa: TRY400 (the TS log line)


async def ask_next_queued_question(session: AsyncSession, conversation_id: UUID, to: str, reply: ReplyBase) -> None:
  """Ask the next queued question, if the daily budget and the service window allow one; otherwise the whole queue moves to the app."""
  conversation = await load_conversation(session, conversation_id)
  if conversation is None or conversation.state != "idle":
    return
  queue: list[dict[str, Any]] = conversation.context.get("question_queue") or []
  if not queue:
    return
  now = datetime.now(UTC)

  if not service_window_open(conversation, now) or questions_asked_today(conversation.context, now) >= MAX_QUESTIONS_PER_DAY:
    for waiting in queue:
      await _record_question(session, waiting["type"], UUID(waiting["inbox_item_id"]), iso_ms(now), moved_to_app=True)
    await update_conversation(session, conversation, lambda _current, context: {"context": {**context, "question_queue": []}})
    return

  kind: QuestionType = queue[0]["type"]
  item_id = UUID(queue[0]["inbox_item_id"])

  def popped(current: Conversation, context: ConversationContext) -> ConversationPatch | None:
    # Two answer workers landing together must not both ask it.
    if current.state != "idle" or (context.get("question_queue") or []) != queue:
      return None
    asked = _in_flight({**context, "question_queue": queue[1:]}, kind, str(item_id), now)
    return {"state": _STATE_FOR_QUESTION[kind], "context": asked, "last_outbound_at": now}

  if await update_conversation(session, conversation, popped) is None:
    return

  copy = bot_copy("sv")
  match kind:
    case "representation":
      merchant = reading_field(await repository.read_item_reading(session, item_id), "supplier", "name")
      ref = f"Kvittot från *{merchant}* ser ut som representation." if merchant else None
      body, template = copy.m7_representation(ref=ref), Template.M7_REPRESENTATION
    case "resend":
      body, template = copy.m9_resend(), Template.M9_RESEND
    case "context":
      body, template = copy.m10_context(), Template.M10_CONTEXT
  await _record_question(session, kind, item_id, iso_ms(now))
  await say(session, to, body, template, replace(reply, inbox_item_id=item_id))
