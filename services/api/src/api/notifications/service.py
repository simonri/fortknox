"""Notification services (the channels module's src/lib/notifications). Stubs for the parts other modules need before
channels is ported (PLAN 4.10)."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def resolve_member_email(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> str | None:
  """src/lib/notifications/member-email.ts resolveMemberEmail: one user's email, only while they are still an active
  member of the company. None (never raises) when the user is not a member, has no profile email, or a read fails.
  Stub (PLAN 4.10), needed by invoicing.api.09 (the Peppol health check's sender mail)."""
  raise PortStub("src/lib/notifications/member-email.ts:resolveMemberEmail")
