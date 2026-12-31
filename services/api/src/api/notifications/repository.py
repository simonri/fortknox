"""Queries of the notification services. They run across users, like the TS's service role; a failed read comes back as a Fetched with its
error. The queries of the digital mailboxes raise instead, as their TS did."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import RowMapping, text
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


async def join_byra_teams(session: AsyncSession, user_id: UUID) -> None:
  await session.execute(text("SELECT public.join_byra_teams_for_user(:u)"), {"u": user_id})


async def read_company_identity(session: AsyncSession, company_id: UUID | str) -> RowMapping | None:
  statement = text("SELECT company_name, org_number, address_line1, postal_code, city, is_sandbox FROM company_settings WHERE company_id = :c")
  return (await session.execute(statement, {"c": UUID(str(company_id))})).mappings().one_or_none()


async def read_member_user_ids(session: AsyncSession, company_id: UUID | str) -> list[str]:
  statement = text("SELECT user_id FROM company_members WHERE company_id = :c ORDER BY user_id")
  return [str(user_id) for user_id in await session.scalars(statement, {"c": UUID(str(company_id))})]


async def read_live_companies_by_org_number_ending(session: AsyncSession, last_digits: str) -> Sequence[RowMapping]:
  """The companies, not archived, whose organisationsnummer holds the digits."""
  statement = text("""
    SELECT s.company_id, s.org_number, s.is_sandbox FROM company_settings s JOIN companies c ON c.id = s.company_id
     WHERE s.org_number LIKE :ending AND c.archived_at IS NULL
     ORDER BY s.company_id
  """)
  return (await session.execute(statement, {"ending": f"%{last_digits}%"})).mappings().all()


async def read_bankid_name(session: AsyncSession, user_id: UUID | str) -> Fetched:
  return await fetch(session, "SELECT given_name, surname FROM bankid_identities WHERE user_id = :u", {"u": UUID(str(user_id))})
