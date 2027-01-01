"""What a company gives its agents to know (port of src/lib/agent-skills/knowledge-choices.ts)."""

from collections.abc import Mapping, Sequence
from typing import Final, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.skills.agents import AGENTS, OWN_AGENT_KNOWLEDGE, is_agent_id
from api.agent.skills.atoms import to_summary
from api.agent.skills.company_skills import load_company_skill_rows, own_skill, resolve_own_skill
from api.common.js_regex import js_re
from api.common.shared_types import EntityType
from api.companies.entity_type import resolve_company_entity_type
from api.reconciliation import db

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


# Company-form packs whose law is about one legal form (docs/LEGAL-FORMS.md: form codes only when the law is about that form).
# Fåmansbolag (3:12, lön eller utdelning) and holding structures are aktiebolag law, so an enskild firma is never offered them:
# given to a flow, they would feed its AI the wrong rules. Every pack not listed fits every company.
PACK_LEGAL_FORMS: Final[Mapping[str, tuple[EntityType, ...]]] = {
  "modifier/holding-ab": ("aktiebolag",),
  "modifier/single-shareholder-ab-fmb": ("aktiebolag",),
}

# General packs whose own text (the description and opening lines of .claude/skills/<pack>/SKILL.md) says which legal form they
# are written for. A company of a form that a pack here is written for is offered the packs of its own form and none of those of
# another; a form no text here names is offered every one of them: nothing is decided for it. A pack whose text names no legal
# form, or more than one, is not listed and fits every company.
PACK_WRITTEN_FOR: Final[Mapping[str, tuple[EntityType, ...]]] = {
  "horizontal/swedish-ef-skatteplanering": ("enskild_firma",),
  "horizontal/swedish-tax-planning": ("aktiebolag",),
  "horizontal/swedish-sru-filing": ("aktiebolag",),
}

_FORMS_WITH_OWN_PACK: Final = frozenset(form for forms in PACK_WRITTEN_FOR.values() for form in forms)


def pack_fits_form(atom_id: str, entity_type: EntityType) -> bool:
  """Whether a pack applies to a company of this legal form."""
  if entity_type not in PACK_LEGAL_FORMS.get(atom_id, (entity_type,)):
    return False
  written_for = PACK_WRITTEN_FOR.get(atom_id)
  return written_for is None or entity_type in written_for or entity_type not in _FORMS_WITH_OWN_PACK


async def load_knowledge_options(session: AsyncSession, company_id: UUID) -> list[KnowledgeOption]:
  """Every pack a company can give an agent: live, exposed, top level (references travel with their pack) and written for its
  legal form, then the company's own knowledge items (added by a person) as `own/<id>`. Adding a pack checks against this list,
  so a pack for another legal form cannot be added either."""
  entity_type = await resolve_company_entity_type(session, company_id)
  packs = await db.rows(
    session,
    """
    SELECT id, tier, title, description, version, reviewed_at FROM agent_atom_registry
     WHERE is_active AND mcp_exposed AND parent_atom_id IS NULL ORDER BY tier, id
    """,
  )
  options: list[KnowledgeOption] = [
    {
      "id": row["id"],
      "tier": row["tier"],
      "title": row["title"] if row["title"] is not None else row["id"],
      "summary": to_summary(row["description"], 160),
      "version": row["version"],
      "reviewed_at": row["reviewed_at"],
    }
    for row in packs
    if pack_fits_form(row["id"], entity_type)
  ]
  for row in await load_company_skill_rows(session, company_id):
    skill = own_skill(row)
    if skill and skill.get("itemKind") == "rules":
      options.append(
        {"id": skill["slug"], "tier": "own", "title": skill["name"], "summary": to_summary(skill["summary"], 160), "version": None, "reviewed_at": None}
      )
  return options


async def agent_defaults(session: AsyncSession, company_id: UUID, agent_id: str) -> Sequence[str] | None:
  """The packs an agent ships with; None when the agent does not exist for this company."""
  if is_agent_id(agent_id):
    return AGENTS[agent_id].knowledge
  return OWN_AGENT_KNOWLEDGE if await resolve_own_skill(session, company_id, agent_id) else None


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
