"""src/lib/agent/ask/ask-service.ts: one answer over a bounded read-only tool loop. A stub (PLAN 4.10) until agent.api.04."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.ask.errors import Locale
from api.ai.types import AiChatTurn
from api.common.port_stub import PortStub

type AskTier = Literal["assistant", "heavy"]


@dataclass(frozen=True, slots=True)
class AskRequest:
  session: AsyncSession
  company_id: UUID
  question: str
  # Page-provided context the model may answer from (a report summary, the figures on screen).
  page_context: str | None = None
  # The app path the user asked from, resolved against the real menu.
  route: str | None = None
  locale: Locale | None = None
  # 'heavy' for the deep-reasoning surfaces (bokslut, VAT review), else 'assistant'.
  tier: AskTier | None = None
  # The asking user: required to attach the read-only ledger tools, which run with their identity.
  user_id: UUID | None = None
  # The tool actor id, for the audit trail.
  conversation_id: str | None = None
  # Earlier turns of the thread (load_chat_history), oldest first.
  history: Sequence[AiChatTurn] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class AskResult:
  answer: str
  model: str


async def answer_assistant_question(request: AskRequest) -> AskResult:
  """answerAssistantQuestion. Raises EmptyModelAnswerError when the model returned no text."""
  raise PortStub("src/lib/agent/ask/ask-service.ts:answerAssistantQuestion")
