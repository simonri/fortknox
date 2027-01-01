"""The instructions a company saved or added, and its firm's (src/lib/agent-skills/company-skills.ts and the company_skills
statements of src/app/api/skills/**).

A statement keeps the predicate of the table's policy for it: an owner, admin or member writes the company's own items, and a
team owner or admin the firm's. A row the caller may not change is left alone and answered as None.
"""

from collections.abc import Mapping
from typing import Any, Final, Literal, TypedDict, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.skills.types import CommunityKind, Skill
from api.companies.attribution import Creator, creator_of
from api.reconciliation import db

# The company_skills_update and company_skills_delete policies.
_WRITABLE: Final = f"""(app.current_user_id() IS NULL
  OR company_id IN ({db.WRITER_COMPANIES})
  OR team_id IN (SELECT tm.team_id FROM team_members tm WHERE tm.user_id = app.current_user_id() AND tm.role IN ('owner', 'admin')))"""

_EDITABLE_COLUMNS: Final = frozenset({"name", "description", "body", "share_status", "author_handle", "share_confirmed_at", "kind", "draft", "review_note"})


class CreatedBy(TypedDict, total=False):
  # Who saved an own item: never an e-mail.
  createdBy: dict[str, Any] | None


class CompanySkillRow(TypedDict):
  id: str
  company_id: str | None
  team_id: str | None
  atom_id: str | None
  name: str | None
  description: str | None
  body: str | None
  share_status: Literal["private", "submitted", "published"]
  created_by: str
  updated_at: str
  reviewed_at: str | None
  published_atom_id: str | None
  # Saved by an AI and not yet added by a person: listed, never loadable.
  draft: bool
  kind: CommunityKind
  # Where a published item lives in erp-mafia/accounted-skills.
  review_url: str | None
  # Why a reviewer sent a shared item back (it is private again).
  review_note: str | None


async def load_company_skill_rows(session: AsyncSession, company_id: UUID | str) -> list[CompanySkillRow]:
  """The firm's rows, then the company's own. The caller has authorized company membership; never cache tenant data."""
  found = await db.rows(
    session,
    """
    SELECT s.* FROM company_skills s JOIN companies c ON c.id = CAST(:company_id AS uuid)
     WHERE s.company_id = c.id OR s.team_id = c.team_id
     ORDER BY s.team_id IS NULL, s.id
    """,
    {"company_id": str(company_id)},
  )
  return cast("list[CompanySkillRow]", found)


async def company_team(session: AsyncSession, company_id: UUID) -> str | None:
  row = await db.one(session, "SELECT team_id FROM companies WHERE id = :company_id", {"company_id": company_id})
  return row["team_id"] if row else None


async def administers_team(session: AsyncSession, team_id: str, user_id: UUID) -> bool:
  row = await db.one(
    session,
    "SELECT 1 AS found FROM team_members WHERE team_id = CAST(:team_id AS uuid) AND user_id = :user_id AND role IN ('owner', 'admin')",
    {"team_id": team_id, "user_id": user_id},
  )
  return row is not None


async def catalog_atom_tier(session: AsyncSession, atom_id: str) -> str | None:
  """The tier of an atom a company may add; None when it is not offered."""
  row = await db.one(
    session,
    "SELECT tier FROM agent_atom_registry WHERE id = :atom_id AND is_active AND mcp_exposed AND parent_atom_id IS NULL",
    {"atom_id": atom_id},
  )
  return row["tier"] if row else None


async def insert_company_skill(
  session: AsyncSession,
  *,
  company_id: UUID,
  team_id: str | None,
  created_by: UUID,
  atom_id: str | None = None,
  name: str | None = None,
  description: str | None = None,
  body: str | None = None,
  kind: CommunityKind = "workflow",
) -> dict[str, Any]:
  """Raises the unique violation (23505) when the atom is already added."""
  async with session.begin_nested():
    created = await db.one(
      session,
      """
      INSERT INTO company_skills (company_id, team_id, created_by, atom_id, name, description, body, kind)
      VALUES (CAST(:company_id AS uuid), CAST(:team_id AS uuid), :created_by, :atom_id, :name, :description, :body, :kind)
      RETURNING id
      """,
      {
        "company_id": None if team_id else str(company_id),
        "team_id": team_id,
        "created_by": created_by,
        "atom_id": atom_id,
        "name": name,
        "description": description,
        "body": body,
        "kind": kind,
      },
    )
  assert created is not None
  return created


def _scope(row: CompanySkillRow) -> str:
  """A firm's item by its team, a company's own by its company."""
  return "team_id = CAST(:team_id AS uuid)" if row["team_id"] else "company_id = CAST(:company_id AS uuid)"


def _scope_params(row: CompanySkillRow) -> dict[str, str | None]:
  return {"team_id": row["team_id"]} if row["team_id"] else {"company_id": row["company_id"]}


async def update_company_skill(session: AsyncSession, row: CompanySkillRow, changes: dict[str, Any]) -> dict[str, Any] | None:
  """`changes` on the row while it still has the share status it was read with; None when it does not, or the caller may not
  change it."""
  assert changes.keys() <= _EDITABLE_COLUMNS
  return await db.one(
    session,
    f"""
    UPDATE company_skills SET {", ".join(f"{column} = :{column}" for column in changes)}
     WHERE id = CAST(:id AS uuid) AND {_scope(row)} AND share_status = :was_status AND {_WRITABLE}
    RETURNING id
    """,
    {**changes, **_scope_params(row), "id": row["id"], "was_status": row["share_status"]},
  )


async def delete_company_skill(session: AsyncSession, row: CompanySkillRow) -> dict[str, Any] | None:
  return await db.one(
    session,
    f"DELETE FROM company_skills WHERE id = CAST(:id AS uuid) AND {_scope(row)} AND share_status = 'private' AND {_WRITABLE} RETURNING id",
    {**_scope_params(row), "id": row["id"]},
  )


async def delete_knowledge_choices(session: AsyncSession, row: CompanySkillRow) -> None:
  """The knowledge chosen for a deleted flow goes with it: in the company, or for a firm's flow in every company the caller
  writes in (the company_agent_knowledge_delete policy)."""
  async with session.begin_nested():
    await db.execute(
      session,
      f"""
      DELETE FROM company_agent_knowledge
       WHERE agent_id = :agent_id AND (CAST(:company_id AS uuid) IS NULL OR company_id = CAST(:company_id AS uuid))
         AND (app.current_user_id() IS NULL OR company_id IN ({db.WRITER_COMPANIES}))
      """,
      {"agent_id": f"own/{row['id']}", "company_id": None if row["team_id"] else row["company_id"]},
    )


def creator_json(row: CompanySkillRow, creators: Mapping[str, Creator] | None) -> CreatedBy:
  """`createdBy` when the creators were read; without them a skill carries none."""
  if creators is None:
    return {}
  creator = creator_of(creators, row["created_by"])
  return {"createdBy": {"name": creator.name, "deleted": creator.deleted} if creator else None}


async def resolve_own_skill(session: AsyncSession, company_id: UUID | str, slug: str) -> Skill | None:
  """An own item of the company or its firm by its slug (`own/<id>`); None for any other slug."""
  if not slug.startswith("own/"):
    return None
  row = next((row for row in await load_company_skill_rows(session, company_id) if f"own/{row['id']}" == slug), None)
  return own_skill(row) if row else None


def own_skill(row: CompanySkillRow, creators: Mapping[str, Creator] | None = None) -> Skill | None:
  """The row as a skill an AI may load; None for an installed pack and for a draft no person has added."""
  if row["atom_id"] or row["draft"] or not row["name"] or not row["body"]:
    return None
  return {
    "slug": f"own/{row['id']}",
    "name": row["name"],
    "summary": row["description"] or "",
    "body": row["body"],
    "tags": ["own"],
    "tier": "own",
    "source": "own",
    "reviewedAt": row["reviewed_at"],
    "itemKind": row["kind"],
    **creator_json(row, creators),
  }
