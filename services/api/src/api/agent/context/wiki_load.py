"""The wiki's two reads, each the agent's own tool run on the server (port of src/lib/agent-context/wiki-load.ts): gnubok_get_agent_briefing for
the context view and gnubok_get_record for a record page. Core reaches them through the agent tool registry, never by importing the MCP
package. A build without it has no such tools, and both reads say so instead of failing.

The tools run as the caller, as the in-app chat runs them, and the reads stay inside the active company the route resolved.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.context.context_window import briefing_text, describe_context_window
from api.agent.context.remembered_facts import REMEMBERED_FACTS_CHAR_BUDGET
from api.agent.context.wiki_record import BRAIN_RECORD_KINDS, WikiRecordKind, WikiRecordView, describe_record
from api.agent.tools.registry import agent_tool_registry
from api.agent.tools.types import AgentActorContext
from api.api_keys.scope_catalog import DEFAULT_OAUTH_SCOPES
from api.arkiv.flag import is_arkiv_brain_enabled

BRIEFING_TOOL: Final = "gnubok_get_agent_briefing"
RECORD_TOOL: Final = "gnubok_get_record"


@dataclass(frozen=True, slots=True)
class AgentContext:
  # The ContextWindow (context_window.describe_context_window).
  window: dict[str, Any]
  text: str
  scopes: Literal["default_connector"] = "default_connector"


@dataclass(frozen=True, slots=True)
class WikiRecord:
  record: WikiRecordView
  text: str


async def load_agent_context(session: AsyncSession, company_id: UUID, user_id: UUID) -> AgentContext | None:
  """The briefing as a Claude or ChatGPT connector receives it; None where the tool is not installed. The scopes are the connector default: they
  decide only which recommended tools are marked callable, never what the company's context holds."""
  tool = await agent_tool_registry.get(BRIEFING_TOOL)
  if tool is None:
    return None
  actor = AgentActorContext(type="user", id=str(user_id))
  briefing = await tool.execute({"__keyScopes": list(DEFAULT_OAUTH_SCOPES)}, company_id, user_id, session, actor)
  if not isinstance(briefing, Mapping):
    raise TypeError("The briefing tool answered no object")
  return AgentContext(describe_context_window(briefing, REMEMBERED_FACTS_CHAR_BUDGET), briefing_text(briefing))


async def load_wiki_record(
  session: AsyncSession, company_id: UUID, user_id: UUID, kind: WikiRecordKind, record_id: str
) -> WikiRecord | Literal["not_found", "not_enabled", "unavailable"]:
  """One record as get_record answers it. Kind and id are validated by the caller."""
  # get_record refuses these outside the brain rollout; asking first keeps the answer typed.
  if kind in BRAIN_RECORD_KINDS and not is_arkiv_brain_enabled(company_id):
    return "not_enabled"
  tool = await agent_tool_registry.get(RECORD_TOOL)
  if tool is None:
    return "unavailable"
  try:
    answer = await tool.execute({"record_ref": f"{kind}:{record_id}"}, company_id, user_id, session, AgentActorContext(type="user", id=str(user_id)))
  except Exception as err:
    match getattr(err, "code", None):
      case "NOT_FOUND":
        return "not_found"
      case "ARKIV_NOT_ENABLED":
        return "not_enabled"
      case _:
        raise
  if not isinstance(answer, Mapping):
    raise TypeError("get_record answered no object")
  return WikiRecord(describe_record(kind, record_id, answer), briefing_text(answer))
