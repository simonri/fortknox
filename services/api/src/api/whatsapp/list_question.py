"""The question list in the chat (port of src/extensions/general/whatsapp-inbox/lib/list-question.ts, with list_question_offers and
list_question_replies). An open question from a company's question list (company_questions, api.agent.questions) is sent to a linked
person as one message with reply buttons, and their tap or written reply answers it through the path the app uses, with the door
recorded as whatsapp. The list is switched on per company (COMPANY_QUESTIONS_COMPANY_IDS, off by default).

Such a question is a "list question" here. The "company question" of company_question.py is something else: the choice of which company a
receipt belongs to.

State, kept in this module: the question in flight is context.pending_question with type 'list_question', on a conversation that stays
idle. A receipt question or a company choice that comes after takes the slot as it does on any idle conversation. QUESTION_TTL after it
was sent the question expires here: nothing is sent, it stays open on the list, and it is not sent in this conversation again
(context.list_questions_expired). A question that ends through another door leaves every conversation it is in flight in, and nothing is
said (clear_ended_list_question), except for one closed as settled (list_question_replies.settle_list_question).

A written reply: the webhook marks the inbound row with the question it answers (list_question_reply_marker), and the worker answers that
question from the marker, whatever happened to the conversation in between."""

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.common.invariants.uuid import is_uuid
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.switches.company_questions_switch import is_company_questions_enabled
from api.transactions.payments.order_release import keep_written
from api.whatsapp import repository
from api.whatsapp.conversation import LIST_QUESTION, QUESTION_TTL, ConversationPatch, parse_iso, update_conversation
from api.whatsapp.item_context import QuestionEvent
from api.whatsapp.rows import Conversation, ConversationContext, iso_ms

log = create_logger("whatsapp-inbox/list-question")

# The jobs (api.whatsapp.jobs) of the question list's events that say something in the chat.
LIST_QUESTION_FILED: Final = "whatsapp.list_question_filed"
LIST_QUESTION_SETTLED: Final = "whatsapp.list_question_settled"
LIST_QUESTION_PREPARED: Final = "whatsapp.list_question_prepared"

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


def list_question_of(context: ConversationContext) -> dict[str, Any] | None:
  """The list question in the conversation's slot, whatever its age."""
  pending = context.get("pending_question")
  return pending if pending and pending["type"] == LIST_QUESTION and pending.get("question_id") and pending.get("company_id") else None


def list_question_expired(pending: dict[str, Any], now: datetime) -> bool:
  return now - parse_iso(pending["asked_at"]) > QUESTION_TTL


def remember_expired(context: ConversationContext, question_id: str) -> list[str]:
  kept = [question for question in context.get("list_questions_expired") or [] if question != question_id]
  return [*kept, question_id][-_EXPIRED_MEMORY:]


def pending_list_question(conversation: Conversation, now: datetime | None = None) -> ListQuestionRef | None:
  """The list question a written reply answers: in flight on an idle conversation, inside its 48 hours, and of a company the question
  list is still switched on for."""
  pending = list_question_of(conversation.context) if conversation.state == "idle" else None
  if pending is None or list_question_expired(pending, now or datetime.now(UTC)):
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


# ── Other doors ───────────────────────────────────────────────────────────────────────────────────────────────────


async def conversations_holding(session: AsyncSession, question_id: str) -> list[Conversation]:
  """The conversations that hold the question in their slot. Raises when the read fails."""
  found = await repository.read_conversations_holding(session, question_id, _SCAN_LIMIT)
  if found.error:
    raise RuntimeError(f"conversations could not be read: {found.error['message']}")
  return [Conversation.of(row) for row in found.rows]


async def clear_list_question(session: AsyncSession, conversation: Conversation, question_id: str) -> bool:
  """Take the question out of the conversation's slot when it is the one in it. True when this call took it out."""

  def without(_current: Conversation, context: ConversationContext) -> ConversationPatch | None:
    held = list_question_of(context)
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
    for conversation in await conversations_holding(session, question_id):
      await clear_list_question(session, conversation, question_id)
  except Exception as err:
    log.warn("an ended question was not cleared from its conversations", {"questionId": question_id, "error": error_message(err)})


# ── The 48 hours ──────────────────────────────────────────────────────────────────────────────────────────────────


async def append_list_question_history(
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
    pending = list_question_of(conversation.context)
    if pending is None or not list_question_expired(pending, now):
      continue
    if await update_conversation(session, conversation, partial(_expire, pending)) is None:
      continue
    await append_list_question_history(session, company_id=pending["company_id"], question_id=pending["question_id"], event_type="ChannelQuestionExpired")
    await keep_written(session)
    expired += 1
  return expired


def _expire(pending: dict[str, Any], _current: Conversation, context: ConversationContext) -> ConversationPatch | None:
  held = list_question_of(context)
  if held is None or (held["question_id"], held["asked_at"]) != (pending["question_id"], pending["asked_at"]):
    return None
  del context["pending_question"]
  context["list_questions_expired"] = remember_expired(context, pending["question_id"])
  return {"context": context}
