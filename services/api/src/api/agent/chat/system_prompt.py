"""The assistant's system prompt (port of src/lib/agent/chat/system-prompt.ts). flattenMemoryContent is
ported; the prompt itself is a stub (PLAN 4.10) until agent.api.04 part 3, with the TS's shapes."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.ask.errors import Locale
from api.agent.fiscal_years import FiscalYearInventoryRow
from api.agent.intents.registry import AgentIntent
from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.common.zod import js_trim

_WHITESPACE = js_re(r"\s+", "g")
_MARKER_RUN = js_re(r"[#>`*_|-]{2,}", "g")
# Leading markers only, and only real ones. A Markdown bullet is a dash, star or plus FOLLOWED BY whitespace, so "-50 kr" is not
# one: stripping it would flip the sign of a stored money fact.
_LEADING_MARKERS = js_re(r"^(?:[#>|`]+\s*|[-*+]\s+)+")


def flatten_memory_content(content: str) -> str:
  """flattenMemoryContent: human-typed text on one line, without the Markdown structure that could read as a new prompt section."""
  flat = _WHITESPACE.sub(" ", content)
  flat = _MARKER_RUN.sub(lambda run: run.group()[0], flat)
  return js_trim(_LEADING_MARKERS.sub("", flat, count=1))


class VatStatus(TypedDict):
  vat_registered: bool
  vat_number: str | None


@dataclass(frozen=True, slots=True)
class PromptFacts:
  """buildSystemPrompt's BuildArgs."""

  intent: AgentIntent
  company_id: UUID
  company_name: str
  first_name: str | None
  profile_summary: str | None
  # {content, kind}, the most relevant first.
  ranked_memory: Sequence[Mapping[str, str]]
  vat_status: VatStatus | None
  # swedish_today(): anchors "förra månaden" and "förfallen" to the real date.
  today: str
  # Newest first.
  fiscal_years: Sequence[FiscalYearInventoryRow] = ()
  locale: Locale = "sv"


@dataclass(frozen=True, slots=True)
class PromptBlocks:
  # The Messages API's `system` blocks.
  blocks: list[dict[str, Any]]
  # SHA-256 of the blocks, stamped on what the turn stages so an audit can tell what the model was looking at.
  prompt_hash: str
  atoms_loaded: list[str]


async def build_system_prompt(session: AsyncSession, facts: PromptFacts) -> PromptBlocks:
  """buildSystemPrompt."""
  raise PortStub("src/lib/agent/chat/system-prompt.ts:buildSystemPrompt")
