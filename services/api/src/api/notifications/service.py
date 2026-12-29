"""Notification services (the channels module's src/lib/notifications): who a notification mail may go to.

A mail goes only to active members of the company: that a notification exists is itself sensitive. The lookups are best effort. A failed read
is logged and answers "no recipient", because a mail must never fail the sync or cron that sends it.

join_byra_teams_on_confirmed_email is still a stub (PLAN 4.10)."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.documents.repository import Fetched
from api.notifications import repository

log = create_logger("member-email")


async def resolve_member_email(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> str | None:
  """One user's email, only while they are a member of the company. None (never raises) when they are not, have no profile email, or a read
  fails."""
  where = {"companyId": str(company_id), "userId": str(user_id)}
  members = await repository.read_members(session, company_id, [user_id])
  if _failed(members, "could not read company members for notification recipient", where) or members.first is None:
    return None
  profiles = await repository.read_profile_emails(session, [members.first["user_id"]])
  if _failed(profiles, "could not read profile email for notification recipient", where) or profiles.first is None:
    return None
  return profiles.first["email"]


async def resolve_company_admin_emails(session: AsyncSession, company_id: UUID | str) -> list[str]:
  """The emails of the company's owners and admins, for company-wide mail: trimmed, lowercased and without duplicates."""
  emails = await _emails_of(session, company_id, await repository.read_members_with_role(session, company_id, ["owner", "admin"]))
  return list(dict.fromkeys(email.lower() for email in emails.values()))


async def resolve_member_emails(session: AsyncSession, company_id: UUID | str, user_ids: Sequence[UUID]) -> dict[str, str]:
  """The trimmed emails of several people by user id (as text), each only while a member of the company."""
  if not user_ids:
    return {}
  return await _emails_of(session, company_id, await repository.read_members(session, company_id, user_ids))


async def _emails_of(session: AsyncSession, company_id: UUID | str, members: Fetched) -> dict[str, str]:
  """The members' emails by user id. Deleted accounts and blank addresses are left out."""
  where = {"companyId": str(company_id)}
  if _failed(members, "could not read company members for notification recipients", where) or not members.rows:
    return {}
  profiles = await repository.read_profile_emails(session, [member["user_id"] for member in members.rows])
  if _failed(profiles, "could not read profile emails for notification recipients", where):
    return {}
  emails = {str(profile["id"]): (profile["email"] or "").strip() for profile in profiles.rows if not profile["deleted_at"]}
  return {user_id: email for user_id, email in emails.items() if email}


def _failed(found: Fetched, message: str, where: dict[str, Any]) -> bool:
  if found.error:
    log.warn(message, {**where, "error": found.error["message"]})
  return found.error is not None


async def join_byra_teams_on_confirmed_email(session: AsyncSession, user_id: UUID) -> None:
  """function:join_byra_teams_on_confirmed_email (Accounted's AFTER INSERT and AFTER UPDATE OF email_confirmed_at, email
  triggers on auth.users, 20261103231023_allowlist_team_role_auto_join.sql): call public.join_byra_teams_for_user when a
  user is created with users.email_verified true, when email_verified flips to true and when a verified user's address
  changes, catching and logging any failure as the trigger's RAISE WARNING did. Stub (PLAN 4.10), needed by
  platform.schema.04; nothing calls it until channels ports it with its call sites."""
  raise PortStub("function:join_byra_teams_on_confirmed_email")
