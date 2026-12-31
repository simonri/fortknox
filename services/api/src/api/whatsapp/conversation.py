"""Deterministic conversation state (port of src/extensions/general/whatsapp-inbox/lib/conversation.ts): plain code over
whatsapp_conversations.

The `context` jsonb column carries, per conversation:
  - pin_expires_at          8h sliding company-pin TTL (companion of company_id)
  - pin_source              how the live pin was chosen (button/list/numbered)
  - company_options         ordered options behind an open company question, so a digit reply maps to a company id
  - pending_question        the one in-flight question (type, inbox_item_id, asked_at; a list question also question_id, company_id)
  - question_queue          questions admitted for later (burst budget of 2)
  - recent_questions        asked-question log for late answers (<= 7 days)
  - budget                  daily content-question counter (Europe/Stockholm)
  - list_question_budget    daily list-question counter, counted beside it
  - list_question_slots     list questions the latest burst still allows
  - list_questions_expired  list questions that expired here unanswered

`context` is read, modified and written whole, and its writers (burst-ack winner, answer worker, company-choice handler, sweep) hold
different claims, so they are not serialized against each other. Every context write therefore goes through update_conversation, which
guards on the updated_at it read and re-applies the mutation against fresh state when it loses. Media staging deliberately does not
go through context (staged refs live as whatsapp_messages rows), so parallel webhook deliveries never race on this column.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, TypedDict, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.js_error import error_message
from api.common.logger import create_logger
from api.whatsapp import repository
from api.whatsapp.messages import Template
from api.whatsapp.phone_crypto import decrypt_phone
from api.whatsapp.rows import Conversation, ConversationContext, PhoneLink

log = create_logger("whatsapp-inbox/conversation")

_DAY: Final = timedelta(days=1)
_BURST: Final = timedelta(minutes=10)
_REPLIES_PER_DAY: Final = 3


async def _throttled(session: AsyncSession, phone_hash: str, templates: Sequence[Template], window: timedelta, unreadable: str) -> bool:
  """Whether one of these templates went to the phone within `window`, or three times within a day. Fails closed: when the window
  cannot be read nothing goes out."""
  now = datetime.now(UTC)
  sent = await repository.read_sent_templates(session, phone_hash, templates, now - _DAY, _REPLIES_PER_DAY)
  if sent.error:
    log.warn(unreadable, {"error": sent.error["message"]})
    return True
  return len(sent.rows) >= _REPLIES_PER_DAY or any(row["created_at"] > now - window for row in sent.rows)


async def greeting_throttled(session: AsyncSession, phone_hash: str, *, media: bool = False) -> bool:
  """Whether another M1 greeting to this phone would exceed the cap: one an hour, three a day, then silence. A message with an image or
  document hands over a receipt someone expects to be handled, so there repeats are suppressed only inside a 10-minute burst (one
  burst of photos earns exactly one M1)."""
  window = _BURST if media else timedelta(hours=1)
  return await _throttled(session, phone_hash, [Template.M1_UNLINKED], window, "greeting throttle window unreadable; staying silent")


async def bad_code_throttled(session: AsyncSession, phone_hash: str) -> bool:
  """Whether another code reply (M2 bad code, or M21 could not check) would exceed its cap while the pre-binding quota, which normally
  bounds them, is unavailable. Both templates share one window: they answer the same inbound shape. The caller then falls through to
  the throttled M1."""
  return await _throttled(session, phone_hash, [Template.M2_BAD_CODE, Template.M21_CODE_RETRY], _BURST, "bad-code throttle window unreadable; withholding M2")


COMPANY_PIN_TTL: Final = timedelta(hours=8)
QUESTION_TTL: Final = timedelta(hours=48)
LATE_ANSWER_MAX_AGE: Final = timedelta(days=7)
DEBOUNCE_WINDOW: Final = timedelta(seconds=12)
MAX_QUESTIONS_PER_BURST: Final = 2
MAX_QUESTIONS_PER_DAY: Final = 6

# error_message marker of whatsapp_messages rows parked while the company question is open. The answer handler re-opens exactly these.
STAGED_AWAITING_COMPANY: Final = "staged_awaiting_company"
# Marker of a parked row whose media Meta no longer serves: excluded from any later re-open.
COMPANY_CHOICE_EXPIRED: Final = "company_choice_expired"
# Outer bound on how long a staged receipt is worth keeping, not a promise about Meta's media retention: Meta answered 400 for an
# 11-day-old media id, so the drains ask Meta per row before releasing anything, and this only spares them the round trip for rows so
# old the answer is no longer in doubt.
STAGED_MEDIA_MAX_AGE: Final = timedelta(days=30)
# Terminal marker when the company question could not be asked at all: the sender has fewer than 2 companies to choose between, so
# nothing changes until they fix the linking in the app. M19 tells them why.
NO_COMPANY_OPTIONS: Final = "no_company_options"

type QuestionType = Literal["representation", "context", "resend"]
# A question from the company's question list (company_questions), put in the chat by list_question. Its pending_question rides on a
# conversation that stays idle.
LIST_QUESTION: Final = "list_question"


def parse_iso(at: str) -> datetime:
  return datetime.fromisoformat(at)


def _conversation(row: dict[str, Any] | None) -> Conversation | None:
  return Conversation.of(row) if row else None


async def get_or_create_conversation(session: AsyncSession, phone_link_id: UUID) -> Conversation | None:
  existing = (await repository.find_conversation_of_link(session, phone_link_id)).first
  return _conversation(existing or (await repository.insert_conversation(session, {"phone_link_id": phone_link_id})).first)


async def load_conversation(session: AsyncSession, conversation_id: UUID) -> Conversation | None:
  return _conversation((await repository.find_conversation(session, conversation_id)).first)


class ConversationPatch(TypedDict, total=False):
  """Fields a conversation write may touch. Anything omitted stays as it is."""

  state: str
  context: ConversationContext
  company_id: UUID | None
  last_outbound_at: datetime
  pending_ack: bool
  debounce_until: datetime


async def update_conversation(
  session: AsyncSession, conversation: Conversation, mutate: Callable[[Conversation, ConversationContext], ConversationPatch | None], max_attempts: int = 4
) -> Conversation | None:
  """Optimistic-concurrency write of a conversation row: the row as written, or None.

  A blind update by id silently clobbers whatever landed in between: resurrected questions, a wiped pending_question, dropped queue
  entries. The updated_at trigger makes that column a revision, so guarding on the value the mutation was derived from makes every
  write a compare-and-set. On a lost race the row is reloaded and `mutate` runs again against fresh state; returning None from it
  aborts (the work is done, or no longer applies)."""
  current: Conversation | None = conversation
  for _ in range(max_attempts):
    if current is None:
      return None
    patch = mutate(current, dict(current.context))
    if patch is None:
      return None
    written = await repository.update_conversation_if_unchanged(session, current.id, current.updated_at, cast(dict[str, Any], patch))
    if written.error:
      # A failed statement is no lost race: the TS carried on as if the patch had landed.
      return replace(current, **patch)
    if written.first:
      return _conversation(written.first)
    current = await load_conversation(session, current.id)
  log.warn("conversation write gave up after concurrent modifications", {"conversationId": str(conversation.id)})
  return None


async def claim_ack(session: AsyncSession, conversation_id: UUID) -> bool:
  """Atomic burst-ack claim: exactly one caller per debounce window wins, everyone else stays silent."""
  return (await repository.claim_pending_ack(session, conversation_id, datetime.now(UTC))).first is not None


# The conversation's daily counters: receipt questions and list questions.
type DailyCounter = Literal["budget", "list_question_budget"]


def questions_asked_today(context: ConversationContext, now: datetime | None = None, counter: DailyCounter = "budget") -> int:
  """Questions already asked today (rolls over at Stockholm midnight)."""
  budget = context.get(counter)
  return budget["count"] if budget and budget["day_key"] == today_iso_stockholm(now or datetime.now(UTC)) else 0


def bump_budget(context: ConversationContext, asked: int, now: datetime | None = None, counter: DailyCounter = "budget") -> dict[str, Any]:
  """Negative `asked` refunds a question whose send failed; never below zero."""
  at = now or datetime.now(UTC)
  return {"day_key": today_iso_stockholm(at), "count": max(0, questions_asked_today(context, at, counter) + asked)}


def has_live_pin(conversation: Conversation, now: datetime | None = None) -> bool:
  """Whether the company pin on the conversation is present and unexpired."""
  expires_at = conversation.context.get("pin_expires_at")
  return conversation.company_id is not None and bool(expires_at) and parse_iso(expires_at) > (now or datetime.now(UTC))


def service_window_open(conversation: Conversation, now: datetime | None = None) -> bool:
  """Whether the 24h service window is open (we may send free-form replies)."""
  expires_at = conversation.service_window_expires_at
  return expires_at is not None and expires_at > (now or datetime.now(UTC))


# Question types a free-text reply can answer. Resend needs media.
type TextAnswerableQuestionType = Literal["representation", "context"]
_TEXT_ANSWERABLE: Final = frozenset({"representation", "context"})


@dataclass(frozen=True, slots=True)
class AnswerTarget:
  type: TextAnswerableQuestionType
  inbox_item_id: str
  # Matched outside an awaiting_* state (quoted or recent).
  late: bool
  # The quoted receipt's question was already answered: a correction, appended to the note instead of overwriting the answer.
  follow_up: bool | None = None


async def resolve_answer_target(
  session: AsyncSession, conversation: Conversation, quoted_wamid: str | None, now: datetime | None = None
) -> AnswerTarget | None:
  """Which question a free-text message answers.

  1. A quoted reply names its receipt, so it wins over everything else, including an unrelated pending question and a question that
     receipt has already answered: binding a quoted correction to some other receipt is how the wrong item gets the note.
  2. Otherwise an awaiting_representation/awaiting_context state answers its own pending question.
  3. Otherwise the most recent question asked within 7 days that is not answered yet (moved_to_app still accepts a late answer)."""
  context = conversation.context
  at = now or datetime.now(UTC)

  in_flight = context.get("pending_question") or {}
  pending: AnswerTarget | None = None
  if conversation.state in ("awaiting_representation", "awaiting_context") and in_flight.get("type") in _TEXT_ANSWERABLE and in_flight.get("inbox_item_id"):
    pending = AnswerTarget(type=in_flight["type"], inbox_item_id=in_flight["inbox_item_id"], late=False)

  recent = [
    question
    for question in context.get("recent_questions") or []
    if question["type"] in _TEXT_ANSWERABLE and at - parse_iso(question["asked_at"]) <= LATE_ANSWER_MAX_AGE
  ]
  recent.sort(key=lambda question: parse_iso(question["asked_at"]), reverse=True)

  if quoted_wamid and (quoted_item := await repository.find_quoted_item(session, quoted_wamid)):
    # Quoting the very question that is open: an ordinary answer, not late.
    if pending and pending.inbox_item_id == str(quoted_item):
      return pending
    for question in recent:
      if question["inbox_item_id"] == str(quoted_item):
        return AnswerTarget(type=question["type"], inbox_item_id=question["inbox_item_id"], late=True, follow_up=question["status"] == "answered")

  if pending:
    return pending
  for question in recent:
    if question["status"] != "answered":
      return AnswerTarget(type=question["type"], inbox_item_id=question["inbox_item_id"], late=True)
  return None


def mark_recent_question(context: ConversationContext, inbox_item_id: str, status: Literal["open", "answered", "moved_to_app"]) -> list[dict[str, Any]]:
  return [{**q, "status": status} if q["inbox_item_id"] == inbox_item_id else q for q in context.get("recent_questions") or []]


def append_recent_question(context: ConversationContext, entry: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
  """The recent log with an asked question appended, without entries beyond 7 days and capped at 10."""
  at = now or datetime.now(UTC)
  kept = [q for q in context.get("recent_questions") or [] if at - parse_iso(q["asked_at"]) <= LATE_ANSWER_MAX_AGE]
  return [*kept, entry][-10:]


def extract_recipient(raw_payload: Any) -> str | None:
  """Legacy recipient read: rows persisted before the raw payload was redacted still carry the sender's plaintext number."""
  sender = raw_payload.get("from") if isinstance(raw_payload, dict) else None
  return sender if isinstance(sender, str) and sender else None


def link_recipient(link: PhoneLink | None) -> str | None:
  """The recipient phone (E.164 digits) from the link's encrypted copy, or None when the link has none left to decrypt."""
  if link is None or not link.phone_enc:
    return None
  try:
    return decrypt_phone(link.phone_enc) or None
  except Exception as err:
    # Shredded, or a key rotation: there is no one left to reply to.
    log.warn("could not decrypt phone link for reply", {"error": error_message(err)})
    return None


def resolve_recipient(raw_payload: Any, link: PhoneLink | None) -> str | None:
  """The recipient phone for replies. The authoritative copy is whatsapp_phone_links.phone_enc; the raw_payload copy is the fallback of
  rows written before the redaction."""
  return extract_recipient(raw_payload) or link_recipient(link)


def redact_raw_payload(raw: Any) -> dict[str, Any] | None:
  """The payload as persisted: without the sender's plaintext phone number, everything else verbatim."""
  if not isinstance(raw, dict):
    return None
  return {key: value for key, value in raw.items() if key != "from"}
