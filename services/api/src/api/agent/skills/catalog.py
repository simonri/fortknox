"""Every instruction a company's agents can load (port of src/lib/agent-skills/catalog.ts): the workflows, the packs of the
registry with the company's own choice of them, and what the company or its firm wrote."""

from typing import Any, Literal, NotRequired, TypedDict, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.skills.atoms import load_atoms_as_skills, load_reference_by_id
from api.agent.skills.community_repo import community_page_url
from api.agent.skills.company_skills import CompanySkillRow, creator_json, load_company_skill_rows, own_skill
from api.agent.skills.knowledge_list import chosen_knowledge, is_active_knowledge
from api.agent.skills.types import Skill
from api.agent.skills.workflows import kvittojakten_skills, workflow_skills
from api.companies.attribution import Creator, resolve_creators
from api.reconciliation import db


class Installation(TypedDict):
  installation_id: str
  scope: Literal["company", "team"]


class CatalogSkill(Skill):
  """A skill as the Skills page lists it: the keys are wire names."""

  active: bool
  installations: list[Installation]
  shareStatus: NotRequired[Literal["private", "submitted", "published"]]
  # A published own item: its public page.
  publishedUrl: NotRequired[str | None]
  # A shared own item a reviewer sent back, and why.
  reviewNote: NotRequired[str | None]
  # Saved by an AI, waiting for a person to add it on the Skills page.
  draft: NotRequired[bool]


def _installation(row: CompanySkillRow) -> Installation:
  return {"installation_id": row["id"], "scope": "team" if row["team_id"] else "company"}


def _own_item(row: CompanySkillRow, creators: dict[str, Creator] | None) -> CatalogSkill | None:
  """An own item, an AI's draft included: the page lists it, inactive, and no AI can load it."""
  skill = own_skill(row, creators)
  if skill is None:
    name, body = row["name"], row["body"]
    if row["atom_id"] or not name or not body:
      return None
    skill = {
      "slug": f"own/{row['id']}",
      "name": name,
      "summary": row["description"] or "",
      "body": body,
      "tags": ["own"],
      "tier": "own",
      "source": "own",
      "itemKind": row["kind"],
      **creator_json(row, creators),
    }
  item: CatalogSkill = {**skill, "active": not row["draft"], "installations": [_installation(row)], "shareStatus": row["share_status"]}
  if row["share_status"] == "published" and row["published_atom_id"]:
    item["publishedUrl"] = community_page_url(row["published_atom_id"].removeprefix("community/"))
  if row["share_status"] == "private" and row["review_note"]:
    item["reviewNote"] = row["review_note"]
  if row["draft"]:
    item["draft"] = True
  return item


async def load_skill_catalog(session: AsyncSession, company_id: UUID, *, with_creators: bool = False) -> list[CatalogSkill]:
  """`with_creators` adds who saved each own item, by name (createdBy; the TS's options.creators)."""
  atoms = await load_atoms_as_skills(session)
  rows = await load_company_skill_rows(session, company_id)
  profile = await db.one(session, "SELECT vertical_atoms, modifier_atoms FROM agent_profiles WHERE company_id = :c", {"c": company_id})
  creators = await resolve_creators(session, [row["created_by"] for row in rows if not row["atom_id"]]) if with_creators else None
  chosen = chosen_knowledge(profile, cast("list[dict[str, Any]]", rows))
  shipped: list[CatalogSkill] = [
    {
      **skill,
      "source": "community" if skill["tier"] == "community" else "accounted",
      "active": skill["tier"] == "workflow" or is_active_knowledge(skill["tier"], skill["slug"], chosen),
      "installations": [_installation(row) for row in rows if row["atom_id"] == skill["slug"]],
    }
    for skill in [*workflow_skills, *atoms]
  ]
  return [*shipped, *(item for row in rows if (item := _own_item(row, creators)))]


async def load_catalog_skill(
  session: AsyncSession, company_id: UUID, slug: str, *, include_inactive: bool = False, with_creators: bool = False
) -> Skill | None:
  """One item with its body. `include_inactive`: the Skills page may read drafts; an agent never may."""
  for item in await load_skill_catalog(session, company_id, with_creators=with_creators):
    if item["slug"] == slug:
      return None if item.get("draft") and not include_inactive else item
  # Kvittojakten is not listed (one body per client), but each body loads by its slug.
  for skill in kvittojakten_skills:
    if skill["slug"] == slug:
      return skill
  return None if slug.startswith("own/") else await load_reference_by_id(session, slug)
