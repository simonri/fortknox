"""Rows for the agent-knowledge pg tests (company_skills, company_agent_knowledge, community_feedback,
agent_atom_registry): the inserts Accounted's tests/pg/{community-*,company-*,own-knowledge-in-flows}.sql make.
"""

import json
from typing import Any
from uuid import UUID

from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, scalar, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def insert_atom(
  session: AsyncSession,
  atom_id: str,
  tier: str,
  title: str,
  description: str,
  *,
  body: str = "body",
  body_path: str = "x",
  parent_atom_id: str | None = None,
  is_active: bool = True,
  mcp_exposed: bool = True,
  trigger_signals: dict[str, Any] | None = None,
) -> None:
  await session.execute(
    text("""
      INSERT INTO agent_atom_registry (id, tier, title, description, body_path, body, parent_atom_id, is_active, mcp_exposed, trigger_signals)
      VALUES (:id, :tier, :title, :description, :body_path, :body, :parent, :active, :exposed, coalesce(CAST(:signals AS jsonb), '{}'::jsonb))
    """),
    {
      "id": atom_id,
      "tier": tier,
      "title": title,
      "description": description,
      "body_path": body_path,
      "body": body,
      "parent": parent_atom_id,
      "active": is_active,
      "exposed": mcp_exposed,
      "signals": None if trigger_signals is None else json.dumps(trigger_signals),
    },
  )


async def insert_row(session: AsyncSession, table: str, **columns: Any) -> UUID:
  """INSERT INTO <table> (<columns>) VALUES (...) RETURNING id."""
  names = ", ".join(columns)
  values = ", ".join(f":{name}" for name in columns)
  return await scalar(session, f"INSERT INTO {table} ({names}) VALUES ({values}) RETURNING id", **columns)


async def insert_skill(session: AsyncSession, **columns: Any) -> UUID:
  return await insert_row(session, "company_skills", **columns)


async def member_of(session: AsyncSession, company_id: UUID, role: str = "owner", user_id: UUID | None = None) -> UUID:
  """A user who is a `role` member of the company, with it as their active company."""
  user_id = user_id or await insert_user(session)
  await insert_company_member(session, company_id, user_id, role)
  await set_active_company(session, user_id, company_id)
  return user_id


async def company_with_owner(session: AsyncSession, name: str, *, team_id: UUID | None = None, owner: UUID | None = None) -> tuple[UUID, UUID]:
  """(owner, company): the owner (a new user unless given) created the company, is its owner member and has it
  active."""
  owner = owner or await insert_user(session)
  company = await insert_company(session, owner, name=name, team_id=team_id)
  await member_of(session, company, "owner", owner)
  return owner, company


async def insert_team(session: AsyncSession, created_by: UUID, name: str, *, kind: str | None = None) -> UUID:
  if kind is None:
    return await insert_row(session, "teams", name=name, created_by=created_by)
  return await insert_row(session, "teams", name=name, created_by=created_by, kind=kind)


async def row(session: AsyncSession, table: str, row_id: UUID | str) -> Any:
  return (await session.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": row_id})).mappings().one()
