"""Questions of a company's question list (company_questions) in the chat: src/extensions/general/whatsapp-inbox/lib/list-question.ts.
Ported here: the button ids, the question in flight, the reply marker and taking an ended or expired question out of the chat.
Sending a question and applying a reply are stubs (PLAN 4.10) until channels.api.05. The list is switched on per company
(COMPANY_QUESTIONS_COMPANY_IDS, off by default), and a stub answers as the TS did where it is off."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.common.invariants.uuid import is_uuid
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.common.switches.company_questions_switch import company_questions_rollout, is_company_questions_enabled
from api.transactions.payments.order_release import keep_written
from api.whatsapp import repository
from api.whatsapp.conversation import LIST_QUESTION, QUESTION_TTL, ConversationPatch, parse_iso, update_conversation
from api.whatsapp.graph_api import ReplyBase
from api.whatsapp.item_context import QuestionEvent
from api.whatsapp.rows import Conversation, ConversationContext, PhoneLink, iso_ms

log = create_logger("whatsapp-inbox/list-question")

_TS: Final = "src/extensions/general/whatsapp-inbox/lib/list-question.ts"

# Conversations read per scan.
_SCAN_LIMIT: Final = 50
# Expired questions a conversation remembers.
_EXPIRED_MEMORY: Final = 20

# ── Button ids ────────────────────────────────────────────────────────────────────────────────────────────────────

_BUTTON_PREFIX: Final = "cq:"
_UUID_LENGTH: Final = 36


@dataclass(frozen=True, slots=True)
class QuestionTap:
  """A tap on one of a list question's buttons: an option, or "Vet inte" (option_id None)."""

  company_id: str
  question_id: str
  option_id: str | None


def question_button_id(company_id: str, question_id: str, option_id: str | None) -> str:
  """The id of a list question's reply button: `cq:<company id>:<question id>:o:<option id>`, or `...:k` for "Vet inte". A company
  choice button carries a bare company id, so the prefix tells the two apart."""
  head = f"{_BUTTON_PREFIX}{company_id}:{question_id}"
  return f"{head}:k" if option_id is None else f"{head}:o:{option_id}"


def parse_question_button_id(button_id: str | None) -> QuestionTap | None:
  """The tap a button id stands for, or None when it is not a list question's button."""
  if not button_id or not button_id.startswith(_BUTTON_PREFIX):
    return None
  ids = button_id[len(_BUTTON_PREFIX) :]
  company_id, question_id = ids[:_UUID_LENGTH], ids[_UUID_LENGTH + 1 : 2 * _UUID_LENGTH + 1]
  if not is_uuid(company_id) or not is_uuid(question_id):
    return None
  if ids[_UUID_LENGTH : _UUID_LENGTH + 1] != ":" or ids[2 * _UUID_LENGTH + 1 : 2 * _UUID_LENGTH + 2] != ":":
    return None
  rest = ids[2 * _UUID_LENGTH + 2 :]
  if rest == "k":
    return QuestionTap(company_id, question_id, None)
  if rest.startswith("o:") and len(rest) > 2:
    return QuestionTap(company_id, question_id, rest[2:])
  return None


# ── The question in flight ────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ListQuestionRef:
  """A question, and the company whose list it is on."""

  company_id: str
  question_id: str


def _list_question_of(context: ConversationContext) -> dict[str, Any] | None:
  """The list question in the conversation's slot, whatever its age."""
  pending = context.get("pending_question")
  return pending if pending and pending["type"] == LIST_QUESTION and pending.get("question_id") and pending.get("company_id") else None


def pending_list_question(conversation: Conversation, now: datetime | None = None) -> ListQuestionRef | None:
  """The list question a written reply answers: in flight on an idle conversation, inside its 48 hours, and of a company the question
  list is still switched on for."""
  pending = _list_question_of(conversation.context) if conversation.state == "idle" else None
  if pending is None or (now or datetime.now(UTC)) - parse_iso(pending["asked_at"]) > QUESTION_TTL:
    return None
  return ListQuestionRef(pending["company_id"], pending["question_id"]) if is_company_questions_enabled(pending["company_id"]) else None


# ── The marker on an inbound reply ────────────────────────────────────────────────────────────────────────────────

_REPLY_MARKER_PREFIX: Final = "list_question_reply:"


def list_question_reply_marker(question: ListQuestionRef) -> str:
  """The marker the webhook puts on an inbound text row it read as the reply to a list question. It sits in error_message while the row
  waits for the worker; the row's terminal status replaces it."""
  return f"{_REPLY_MARKER_PREFIX}{question.company_id}:{question.question_id}"


def parse_list_question_reply_marker(marker: str | None) -> ListQuestionRef | None:
  if not marker or not marker.startswith(_REPLY_MARKER_PREFIX):
    return None
  parts = marker.removeprefix(_REPLY_MARKER_PREFIX).split(":")
  return ListQuestionRef(*parts) if len(parts) == 2 and all(map(is_uuid, parts)) else None


# ── Sending a question and applying a tap: channels.api.05 ────────────────────────────────────────────────────────

type ListQuestionOffer = Literal["sent", "not_sent", "send_failed"]
"""sent: the question went out and the conversation holds it. not_sent: a condition did not hold or no question was there to send, and the
conversation is as it was. send_failed: every condition held, the send failed and the conversation was put back."""


async def offer_list_question_on_text(session: AsyncSession, conversation_id: UUID) -> ListQuestionOffer:
  """The person wrote a text nothing else takes: the next open list question of a company they keep the books of is sent in place of the
  fallback reply. Never raises."""
  if not company_questions_rollout():
    return "not_sent"
  raise PortStub(f"{_TS}:offerListQuestionOnText")


async def offer_list_question_after_burst(session: AsyncSession, conversation_id: UUID, *, admitted: int, company_ids: Sequence[UUID | None]) -> None:
  """A burst of receipts has its ack: the oldest open question of the routed company is sent when the burst leaves room for one (`admitted`
  is how many receipt questions it took). Never raises."""
  if not any(is_company_questions_enabled(str(company_id)) for company_id in company_ids if company_id):
    return
  raise PortStub(f"{_TS}:offerListQuestionAfterBurst")


async def offer_list_question_when_done(session: AsyncSession, conversation_id: UUID) -> None:
  """The conversation's receipt questions are done: the next open list question of the routed company is sent when the latest burst has a
  slot left. Never raises."""
  if not company_questions_rollout():
    return
  raise PortStub(f"{_TS}:offerListQuestionWhenDone")


async def apply_list_question_text(
  session: AsyncSession,
  *,
  link: PhoneLink,
  conversation: Conversation,
  question: ListQuestionRef,
  text: str,
  to: str,
  reply: ReplyBase,
  announce_ended: bool,
) -> None:
  """A written reply to a list question, the one the webhook marked the row with. `announce_ended` is False on a retry of the same message:
  what was already said is not said again."""
  if not is_company_questions_enabled(question.company_id):
    await _clear_list_question(session, conversation, question.question_id)
    return
  raise PortStub(f"{_TS}:applyListQuestionText")


async def apply_list_question_tap(
  session: AsyncSession, *, link: PhoneLink, conversation: Conversation | None, tap: QuestionTap, to: str, reply: ReplyBase
) -> None:
  """A tap on a list question's button: the option answers the question, "Vet inte" closes it as dont_know."""
  if not is_company_questions_enabled(tap.company_id):
    return
  raise PortStub(f"{_TS}:applyListQuestionTap")


async def offer_filed_list_question(session: AsyncSession, *, company_id: str, question_id: str) -> None:
  """A question was filed for the company: it is sent to every member the conditions hold for. Never raises."""
  if not is_company_questions_enabled(company_id):
    return
  raise PortStub(f"{_TS}:offerFiledListQuestion")


async def tell_list_prepared(session: AsyncSession, *, company_id: str, question_id: str, operation_id: str) -> None:
  """A staged operation was linked to a question answered in the chat: the person who answered is told once. Never raises."""
  if not is_uuid(question_id) or not is_company_questions_enabled(company_id):
    return
  raise PortStub(f"{_TS}:tellListPrepared")


# ── Other doors ───────────────────────────────────────────────────────────────────────────────────────────────────


async def _conversations_holding(session: AsyncSession, question_id: str) -> list[Conversation]:
  """The conversations that hold the question in their slot. Raises when the read fails."""
  found = await repository.read_conversations_holding(session, question_id, _SCAN_LIMIT)
  if found.error:
    raise RuntimeError(f"conversations could not be read: {found.error['message']}")
  return [Conversation.of(row) for row in found.rows]


async def _clear_list_question(session: AsyncSession, conversation: Conversation, question_id: str) -> bool:
  """Take the question out of the conversation's slot when it is the one in it. True when this call took it out."""

  def without(_current: Conversation, context: ConversationContext) -> ConversationPatch | None:
    held = _list_question_of(context)
    if held is None or held["question_id"] != question_id:
      return None
    del context["pending_question"]
    return {"context": context}

  return await update_conversation(session, conversation, without) is not None


async def clear_ended_list_question(session: AsyncSession, question_id: str) -> None:
  """The question was answered or closed through some door: it is taken out of every conversation it is in flight in. Nothing is sent.
  Never raises."""
  if not is_uuid(question_id):
    return
  try:
    for conversation in await _conversations_holding(session, question_id):
      await _clear_list_question(session, conversation, question_id)
  except Exception as err:
    log.warn("an ended question was not cleared from its conversations", {"questionId": question_id, "error": error_message(err)})


async def settle_list_question(session: AsyncSession, *, company_id: str, question_id: str) -> None:
  """The question was closed as settled through another door: taken out of the conversations it is in flight in, and each is told."""
  if not is_uuid(question_id) or not (await repository.read_conversations_holding(session, question_id, _SCAN_LIMIT)).rows:
    return
  raise PortStub(f"{_TS}:settleListQuestion")


# ── The 48 hours ──────────────────────────────────────────────────────────────────────────────────────────────────


async def _append_list_question_history(
  session: AsyncSession, *, company_id: str, question_id: str, event_type: QuestionEvent, correlation_id: UUID | None = None
) -> None:
  try:
    await append_processing_history_with_session(
      session,
      AppendEventInput(
        company_id=UUID(company_id),
        correlation_id=correlation_id or UUID(question_id),
        aggregate_type="System",
        aggregate_id=UUID(question_id),
        event_type=event_type,
        payload={"channel": "whatsapp", "question_id": question_id, "question_type": LIST_QUESTION},
        actor={"type": "system", "id": "whatsapp-inbound"},
        occurred_at=datetime.now(UTC),
      ),
    )
  except Exception as err:
    log.error("list question history append failed", err, {"questionId": question_id})  # noqa: TRY400 (the TS log line)


async def expire_list_questions(session: AsyncSession, now: datetime) -> int:
  """Take the list questions past their 48 hours out of the chat, for the sweep: how many. Nothing is sent, and the question stays open on
  the list. Raises when they cannot be read."""
  found = await repository.read_expired_list_questions(session, LIST_QUESTION, iso_ms(now - QUESTION_TTL), _SCAN_LIMIT)
  if found.error:
    raise RuntimeError(f"pending list questions could not be read: {found.error['message']}")
  expired = 0
  for conversation in map(Conversation.of, found.rows):
    pending = _list_question_of(conversation.context)
    if pending is None or now - parse_iso(pending["asked_at"]) <= QUESTION_TTL:
      continue
    if await update_conversation(session, conversation, partial(_expire, pending)) is None:
      continue
    await _append_list_question_history(session, company_id=pending["company_id"], question_id=pending["question_id"], event_type="ChannelQuestionExpired")
    await keep_written(session)
    expired += 1
  return expired


def _expire(pending: dict[str, Any], _current: Conversation, context: ConversationContext) -> ConversationPatch | None:
  held = _list_question_of(context)
  if held is None or (held["question_id"], held["asked_at"]) != (pending["question_id"], pending["asked_at"]):
    return None
  del context["pending_question"]
  remembered = [question for question in context.get("list_questions_expired") or [] if question != pending["question_id"]]
  context["list_questions_expired"] = [*remembered, pending["question_id"]][-_EXPIRED_MEMORY:]
  return {"context": context}
