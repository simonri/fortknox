"""What POST /support/ask reads from the support assistant (src/lib/agent/support/*, agent.api.16) and from the question
box's conversation store and failures (src/lib/agent/ask/{persist,errors}.ts, agent.api.04). Stubs (PLAN 4.10) for
workspace.api.02 (api.workspace.support_ask); the agent module replaces each with its port. The rollout switch is
api.agent.rollouts.is_support_assistant_enabled.

Values, the exception and the result shapes are the TS's (RULINGS 1, pinned by tests/workspace/test_support_ask_route.py).
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.ai.types import AiChatTurn, AiProgressEvent
from api.common.port_stub import PortStub

type SupportLocale = Literal["sv", "en"]

# ── lib/agent/support/rate-limit.ts ───────────────────────────────────────────────────────────────────────────────

SUPPORT_DAY_LIMIT_MESSAGE: dict[SupportLocale, str] = {
  "sv": "Du har nått dagens gräns för frågor till AI-assistenten. Skriv till supporten i stället, eller försök igen i morgon.",
  "en": "You have reached today's limit for questions to the AI assistant. Write to support instead, or try again tomorrow.",
}


@dataclass(frozen=True, slots=True)
class SupportLimitResult:
  ok: bool
  scope: Literal["minute", "day"] | None = None


async def check_support_rate_limit(session: AsyncSession, user_id: UUID) -> SupportLimitResult:
  """checkSupportRateLimit: counts the question; 10 a minute and 60 a day per user, open on a failed read."""
  raise PortStub("src/lib/agent/support/rate-limit.ts:checkSupportRateLimit")


# ── lib/agent/support/conversation.ts ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SupportConversation:
  conversation_id: str
  created: bool


async def resolve_support_conversation(
  session: AsyncSession, user_id: UUID, company_id: UUID, conversation_id: str | None, first_question: str, route: str | None = None
) -> SupportConversation | None:
  """resolveSupportConversation: the conversation named, when it is this user's support conversation in this company, or a
  new one. None is the TS's `{ ok: false, reason: 'not_found' }`."""
  raise PortStub("src/lib/agent/support/conversation.ts:resolveSupportConversation")


# ── lib/agent/ask/persist.ts ──────────────────────────────────────────────────────────────────────────────────────


async def load_chat_history(session: AsyncSession, conversation_id: str) -> list[AiChatTurn]:
  """loadChatHistory: the earlier turns, oldest first, clamped."""
  raise PortStub("src/lib/agent/ask/persist.ts:loadChatHistory")


async def persist_user_turn(session: AsyncSession, conversation_id: str, question: str) -> None:
  raise PortStub("src/lib/agent/ask/persist.ts:persistUserTurn")


async def persist_assistant_turn(session: AsyncSession, conversation_id: str, answer: str) -> None:
  """persistAssistantTurn: stores the answer and rolls the conversation row forward."""
  raise PortStub("src/lib/agent/ask/persist.ts:persistAssistantTurn")


# ── lib/agent/support/service.ts ──────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SupportAskRequest:
  session: AsyncSession
  company_id: UUID
  user_id: UUID
  question: str
  # The app path the user asked from.
  route: str | None = None
  locale: SupportLocale | None = None
  # The conversation the turn belongs to: the tool actor id, for the audit trail.
  conversation_id: str | None = None
  history: Sequence[AiChatTurn] = field(default_factory=tuple)
  # The answer as it is written, and which tools the assistant reaches for.
  on_progress: Callable[[AiProgressEvent], None] | None = None


@dataclass(frozen=True, slots=True)
class HandoffOffer:
  reason: str
  summary: str


@dataclass(frozen=True, slots=True)
class SupportAskResult:
  answer: str
  model: str
  # Set when the assistant itself said a person should take over.
  handoff: HandoffOffer | None


async def answer_support_question(request: SupportAskRequest) -> SupportAskResult:
  raise PortStub("src/lib/agent/support/service.ts:answerSupportQuestion")


# ── lib/agent/support/page-texts.ts ───────────────────────────────────────────────────────────────────────────────


def load_page_text_index() -> Any | None:
  """loadPageTextIndex: the generated index of every page's texts, or None when it is not there."""
  raise PortStub("src/lib/agent/support/page-texts.ts:loadPageTextIndex")


def match_route(index: Any, route: str) -> str | None:
  """matchRoute: the route pattern ('/invoices/[id]') of a path, or None for a page outside the index."""
  raise PortStub("src/lib/agent/support/page-texts.ts:matchRoute")


# ── lib/agent/ask/errors.ts ───────────────────────────────────────────────────────────────────────────────────────


class EmptyModelAnswerError(Exception):
  """The model returned no visible text, even after the tool loop's final answer turn. `truncated`: the last turn hit
  max_tokens, so the question needed more than one answer holds."""

  def __init__(self, model: str, *, truncated: bool = False) -> None:
    super().__init__(f"Model {model} returned an empty answer")
    self.code = "empty_model_answer"
    self.truncated = truncated


def empty_answer_message(err: EmptyModelAnswerError, locale: SupportLocale | None = None) -> str:
  """emptyAnswerMessage: what the user is told when no answer came back at all."""
  raise PortStub("src/lib/agent/ask/errors.ts:emptyAnswerMessage")


def provider_unavailable_message(locale: SupportLocale | None = None) -> str:
  """providerUnavailableMessage: what the user is told when the AI provider itself failed."""
  raise PortStub("src/lib/agent/ask/errors.ts:providerUnavailableMessage")


def is_ai_provider_unavailable(err: BaseException) -> bool:
  """isAiProviderUnavailable: a 429, a 5xx or no connection at all, after the SDK's own retries."""
  raise PortStub("src/lib/agent/ask/errors.ts:isAiProviderUnavailable")
