"""src/lib/agent/intents/{types,registry}.ts: what an assistant conversation is for. The shape is the TS's; the registry is a
stub (PLAN 4.10) until agent.api.05."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class IntentAtoms:
  """declarative: the listed horizontal atoms and the company's own are loaded upfront. progressive: metadata only, the agent
  loads a body on demand."""

  mode: Literal["declarative", "progressive"]
  horizontal: Sequence[str]
  include_company_vertical: bool
  include_company_modifiers: bool


@dataclass(frozen=True, slots=True)
class CaptureContext:
  session: AsyncSession
  user_id: UUID
  company_id: UUID


@dataclass(frozen=True, slots=True)
class PromptTemplateInput:
  captured: Any
  profile_summary: str | None
  active_memory: Sequence[Mapping[str, str]]


@dataclass(frozen=True, slots=True)
class AgentIntent:
  # Stable id ('general.help'), persisted on agent_conversations.intent_id.
  id: str
  button_label: str
  sheet_title: str
  atoms: IntentAtoms
  tools: Sequence[str]
  model: str
  # The page context the prompt template needs, read on the first turn.
  capture: Callable[[dict[str, Any], CaptureContext], Awaitable[Any]]
  # The first turn's user message, which the user does not see.
  prompt_template: Callable[[PromptTemplateInput], str]
  # Reasoning effort; None answers without thinking.
  thinking_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None


def get_intent(intent_id: str) -> AgentIntent | None:
  """getIntent: the intent of that id, or None for an unknown or a retired one."""
  raise PortStub("src/lib/agent/intents/registry.ts:getIntent")
