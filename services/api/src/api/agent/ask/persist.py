"""Port of src/lib/agent/ask/persist.ts: thread persistence for the single-call chat console (/chat).

The console answers in one call, but the /chat sidebar and "resume a thread" read the same durable tables the streaming
runtime writes: agent_conversations and agent_messages. Content is stored as the canonical content array
([{type: 'text', text}]), and agent_messages is append-only (no UPDATE or DELETE).

Statements name the user and the company themselves: a conversation is looked up whatever the active company is.
"""

from dataclasses import dataclass
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.ai.types import AiChatTurn
from api.common.invariants.uuid import is_uuid
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_length, js_trim
from api.models.agent import AgentConversation, AgentMessage

# The only intent the single-call console persists under.
CHAT_INTENT_ID: Final = "general.help"

# How much of a thread the model sees on each turn: every resumed turn replays it, so a long-lived thread must not grow
# the prompt without limit. The newest turns win.
HISTORY_MAX_MESSAGES: Final = 16
HISTORY_MAX_CHARS: Final = 10_000
# One turn is clamped too, so a single pasted wall of text cannot eat the whole budget on its own.
_HISTORY_MAX_TURN_CHARS: Final = 3_000

_PREVIEW_MAX: Final = 200
_TITLE_MAX: Final = 80

_WHITESPACE = js_re(r"\s+")
_TRAILING_WHITESPACE = js_re(r"\s+$")

_conversations = AgentConversation.__table__
_messages = AgentMessage.__table__


def _trim_end(value: str) -> str:
  return _TRAILING_WHITESPACE.sub("", value)


def _clamp(value: str, maximum: int) -> str:
  t = _WHITESPACE.sub(" ", js_trim(value))
  return t if js_length(t) <= maximum else f"{_whole_characters(_trim_end(js_slice(t, maximum - 1)))}…"


def _whole_characters(value: str) -> str:
  """A cut inside a surrogate pair as the JSON encoder of Accounted's client sent it: U+FFFD for the lone half."""
  return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def _text_blocks(value: str) -> list[dict[str, str]]:
  return [{"type": "text", "text": value}]


async def find_own_conversation(session: AsyncSession, user_id: UUID, company_id: UUID, conversation_id: str, intent_id: str) -> str | None:
  """The id of a conversation when it is this user's, in this company, of this intent; None otherwise, for a missing one
  and for someone else's alike. Shared with the support assistant (lib/agent/support/conversation.ts)."""
  if not is_uuid(conversation_id):
    return None
  found = (
    await session.execute(
      select(_conversations.c.id).where(
        _conversations.c.id == UUID(conversation_id),
        _conversations.c.user_id == user_id,
        _conversations.c.company_id == company_id,
        _conversations.c.intent_id == intent_id,
      )
    )
  ).scalar_one_or_none()
  return str(found) if found is not None else None


@dataclass(frozen=True, slots=True)
class ResolvedConversation:
  conversation_id: str
  created: bool


async def create_conversation(session: AsyncSession, *, company_id: UUID, user_id: UUID, intent_id: str, context_ref: str | None, title: str) -> str:
  created = await session.execute(
    insert(_conversations)
    .values(company_id=company_id, user_id=user_id, intent_id=intent_id, context_ref=context_ref, title=title)
    .returning(_conversations.c.id)
  )
  return str(created.scalar_one())


async def resolve_chat_conversation(
  session: AsyncSession, user_id: UUID, company_id: UUID, conversation_id: str | None, first_question: str, context_ref: str | None = None
) -> ResolvedConversation | None:
  """The conversation to append this turn to: the one named, when it is this user's general.help thread in this company,
  or a new one titled from the first question. None is the TS's `{ok: false, reason: 'not_found'}`: a 404, never a 403
  that would confirm someone else's id is real."""
  if conversation_id:
    own = await find_own_conversation(session, user_id, company_id, conversation_id, CHAT_INTENT_ID)
    return ResolvedConversation(own, created=False) if own else None
  title = _clamp(first_question, _TITLE_MAX) or "Fråga din assistent"
  created = await create_conversation(session, company_id=company_id, user_id=user_id, intent_id=CHAT_INTENT_ID, context_ref=context_ref, title=title)
  return ResolvedConversation(created, created=True)


async def _append(session: AsyncSession, conversation_id: str, role: Literal["user", "assistant"], content: str) -> None:
  # clock_timestamp(): two turns written in one transaction keep their order (created_at's now() is the transaction's).
  await session.execute(
    insert(_messages).values(conversation_id=UUID(conversation_id), role=role, content=_text_blocks(content), created_at=func.clock_timestamp())
  )


async def persist_user_turn(session: AsyncSession, conversation_id: str, question: str) -> None:
  """Append the user's question as a persisted turn (append-only)."""
  await _append(session, conversation_id, "user", question)


async def persist_assistant_turn(session: AsyncSession, conversation_id: str, answer: str) -> None:
  """Append the assistant's answer and roll the conversation row forward, so the sidebar shows the thread at the top with
  a fresh preview."""
  await _append(session, conversation_id, "assistant", answer)
  # Best-effort: a failed roll-forward only mis-sorts the sidebar row; the answer is already stored above.
  try:
    async with session.begin_nested():
      await session.execute(
        update(_conversations)
        .where(_conversations.c.id == UUID(conversation_id))
        .values(last_message_at=func.clock_timestamp(), last_message_preview=_clamp(answer, _PREVIEW_MAX))
      )
  except SQLAlchemyError:
    pass


def _text_of_content(content: Any) -> str:
  """Plain text of a stored content array; empty for tool-only rows."""
  if isinstance(content, str):
    return js_trim(content)
  if not isinstance(content, list):
    return ""
  texts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
  return js_trim("\n".join(texts))


def _clamp_turn(value: str) -> str:
  if js_length(value) <= _HISTORY_MAX_TURN_CHARS:
    return value
  return f"{_whole_characters(_trim_end(js_slice(value, _HISTORY_MAX_TURN_CHARS)))}…"


async def load_chat_history(session: AsyncSession, conversation_id: str) -> list[AiChatTurn]:
  """The earlier turns of a thread, oldest first, as the model should see them. The caller has already proven ownership.

  - text only: tool rows carry no prose, and hidden rows are prompt scaffolding, never something the user said;
  - alternating, starting with a user turn: consecutive same-role turns are merged, a leading assistant turn is dropped;
  - bounded: the newest HISTORY_MAX_MESSAGES rows, trimmed from the oldest end until they fit HISTORY_MAX_CHARS."""
  rows = (
    await session.execute(
      text("SELECT role, content, hidden FROM agent_messages WHERE conversation_id = :id ORDER BY created_at DESC, id DESC LIMIT :limit").columns(
        content=_messages.c.content.type
      ),
      {"id": UUID(conversation_id), "limit": HISTORY_MAX_MESSAGES},
    )
  ).all()
  turns: list[AiChatTurn] = []
  for row in reversed(rows):
    if row.hidden or row.role not in ("user", "assistant"):
      continue
    words = _text_of_content(row.content)
    if not words:
      continue
    clamped = _clamp_turn(words)
    if turns and turns[-1].role == row.role:
      turns[-1] = AiChatTurn(role=row.role, text=_clamp_turn(f"{turns[-1].text}\n\n{clamped}"))
    else:
      turns.append(AiChatTurn(role=row.role, text=clamped))

  total = sum(js_length(t.text) for t in turns)
  while turns and total > HISTORY_MAX_CHARS:
    total -= js_length(turns.pop(0).text)
  while turns and turns[0].role != "user":
    turns.pop(0)
  return turns
