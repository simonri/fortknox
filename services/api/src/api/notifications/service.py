"""Notification services (the channels module's src/lib/notifications). Stubs for the parts other modules need before
channels is ported (PLAN 4.10)."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def resolve_member_email(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> str | None:
  """src/lib/notifications/member-email.ts resolveMemberEmail: one user's email, only while they are still an active
  member of the company. None (never raises) when the user is not a member, has no profile email, or a read fails.
  Stub (PLAN 4.10), needed by invoicing.api.09 (the Peppol health check's sender mail)."""
  raise PortStub("src/lib/notifications/member-email.ts:resolveMemberEmail")


async def resolve_company_admin_emails(session: AsyncSession, company_id: UUID | str) -> list[str]:
  """src/lib/notifications/member-email.ts resolveCompanyAdminEmails: the emails of a company's owners and admins who are
  still active members, trimmed, lowercased and without duplicates; deleted accounts and members without an email are left
  out. Best effort: a failed read logs and answers []. Stub (PLAN 4.10), needed by banking.api.12 (the bank switch
  campaign's mails)."""
  raise PortStub("src/lib/notifications/member-email.ts:resolveCompanyAdminEmails")


async def resolve_member_emails(session: AsyncSession, company_id: UUID | str, user_ids: Sequence[UUID]) -> dict[str, str]:
  """src/lib/notifications/member-email.ts resolveMemberEmails: the trimmed emails of several people by user id (as text), each only
  while an active member of the company; someone who is not a member, whose account is deleted or who has no profile email is left out.
  Best effort: a failed read logs and answers {}. Stub (PLAN 4.10), needed by banking.api.15 (the payment failed mail)."""
  raise PortStub("src/lib/notifications/member-email.ts:resolveMemberEmails")


async def join_byra_teams_on_confirmed_email(session: AsyncSession, user_id: UUID) -> None:
  """function:join_byra_teams_on_confirmed_email (Accounted's AFTER INSERT and AFTER UPDATE OF email_confirmed_at, email
  triggers on auth.users, 20261103231023_allowlist_team_role_auto_join.sql): call public.join_byra_teams_for_user when a
  user is created with users.email_verified true, when email_verified flips to true and when a verified user's address
  changes, catching and logging any failure as the trigger's RAISE WARNING did. Stub (PLAN 4.10), needed by
  platform.schema.04; nothing calls it until channels ports it with its call sites."""
  raise PortStub("function:join_byra_teams_on_confirmed_email")
