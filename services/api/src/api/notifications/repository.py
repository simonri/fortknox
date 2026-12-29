"""Queries of the notification services. They run across users, like the TS's service role; a failed read comes back as a Fetched with its
error."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents.repository import Fetched, fetch


async def read_members(session: AsyncSession, company_id: UUID | str, user_ids: Sequence[UUID | str]) -> Fetched:
  """Those of the users who are members of the company."""
  return await fetch(
    session,
    """SELECT user_id FROM company_members
        WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND user_id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))""",
    {"c": str(company_id), "ids": [str(user_id) for user_id in user_ids]},
  )


async def read_members_with_role(session: AsyncSession, company_id: UUID | str, roles: Sequence[str]) -> Fetched:
  return await fetch(
    session,
    "SELECT user_id FROM company_members WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND role = ANY(:roles)",
    {"c": str(company_id), "roles": list(roles)},
  )


async def read_profile_emails(session: AsyncSession, user_ids: Sequence[UUID]) -> Fetched:
  return await fetch(session, "SELECT id, email, deleted_at FROM profiles WHERE id = ANY(:ids)", {"ids": list(user_ids)})
