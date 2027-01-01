"""src/lib/agent-skills/knowledge-choices.ts: what a company gives its agents to know. `apply_knowledge_choice` is ported; the
catalogue and the agents' defaults are stubs (PLAN 4.10) until agent.api.03."""

from collections.abc import Sequence
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_regex import js_re
from api.common.port_stub import PortStub

type KnowledgeAction = Literal["add", "remove", "reset"]

_OWN = js_re(r"^own\/[0-9a-f-]{36}$")


class KnowledgeOption(TypedDict):
  # A registry pack's id, or `own/<company_skills.id>` for the company's own knowledge.
  id: str
  tier: Literal["horizontal", "vertical", "modifier", "community", "own"]
  title: str
  summary: str
  version: int | None
  reviewed_at: str | None


async def load_knowledge_options(session: AsyncSession, company_id: UUID) -> list[KnowledgeOption]:
  """loadKnowledgeOptions: every live pack written for the company's legal form, then the company's own knowledge items."""
  raise PortStub("src/lib/agent-skills/knowledge-choices.ts:loadKnowledgeOptions")


async def agent_defaults(session: AsyncSession, company_id: UUID, agent_id: str) -> Sequence[str] | None:
  """agentDefaults: the packs an agent ships with; None when the agent does not exist for this company."""
  raise PortStub("src/lib/agent-skills/knowledge-choices.ts:agentDefaults")


def own_knowledge_id(atom_id: str) -> str | None:
  """`own/<uuid>` is the company's own knowledge item; anything else is a registry pack."""
  return atom_id[4:] if _OWN.match(atom_id) else None


async def apply_knowledge_choice(
  session: AsyncSession, company_id: UUID, agent_id: str, defaults: Sequence[str], action: KnowledgeAction, atom_id: str | None = None
) -> None:
  """One change to what an agent knows. Adding a default back or removing an added pack deletes the row, so the table only
  holds real differences from the agent's defaults."""
  agent = {"company_id": company_id, "agent_id": agent_id}
  if action == "reset" or atom_id is None:
    await session.execute(text("DELETE FROM company_agent_knowledge WHERE company_id = :company_id AND agent_id = :agent_id"), agent)
    return
  own_id = own_knowledge_id(atom_id)
  # Own knowledge is never a default: adding writes a row, taking it away deletes it.
  is_default = own_id is None and atom_id in defaults
  column, value = ("own_skill_id", UUID(own_id)) if own_id else ("atom_id", atom_id)
  if (action == "add") == is_default:
    await session.execute(
      text(f"DELETE FROM company_agent_knowledge WHERE company_id = :company_id AND agent_id = :agent_id AND {column} = :value"),
      {**agent, "value": value},
    )
    return
  await session.execute(
    text(f"""
      INSERT INTO company_agent_knowledge (company_id, agent_id, {column}, included) VALUES (:company_id, :agent_id, :value, :included)
      ON CONFLICT (company_id, agent_id, {column}) DO UPDATE SET included = EXCLUDED.included
    """),
    {**agent, "value": value, "included": action == "add"},
  )
