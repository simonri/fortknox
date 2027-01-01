"""What an assistant conversation is for (port of src/lib/agent/intents/types.ts). Each intent is a module of this package: what
it captures of the page, its skills, its tools, its first prompt and its model."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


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
  # Names of the agent tool registry; one it does not know is left out.
  tools: Sequence[str]
  model: str
  # The page context the prompt template needs, read on the first turn. A failure reaches the route.
  capture: Callable[[dict[str, Any], CaptureContext], Awaitable[Any]]
  # The first turn's user message, which the user does not see.
  prompt_template: Callable[[PromptTemplateInput], str]
  # Reasoning effort; None answers without thinking.
  thinking_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None


PROGRESSIVE: IntentAtoms = IntentAtoms("progressive", [], include_company_vertical=False, include_company_modifiers=False)


def declarative(*horizontal: str, modifiers: bool = True) -> IntentAtoms:
  """The listed skills, the company's vertical and, unless told otherwise, its modifiers."""
  return IntentAtoms("declarative", horizontal, include_company_vertical=True, include_company_modifiers=modifiers)
